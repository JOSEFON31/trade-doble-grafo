"""Bot de memecoins en Solana con grafo: tokens ↔ narrativas ↔ noticias/memes ↔ precio.

Solo simulación (backtest y paper). No firma transacciones ni toca claves.

El grafo
--------
Nodos:
- `token:<mint>`            un memecoin (pool más líquido en Solana)
- `narrativa:<id>`          un tema de meme: perros, gatos, ranas, IA, política, Elon, ...
- `fuente:reddit:<mint>`    menciones del token en Reddit (por hora)
- `fuente:gdelt:<id>`       volumen de noticias de la narrativa (GDELT)
- `fuente:wiki:<artículo>`  atención diaria en Wikipedia a un tema de la narrativa
- `señal:<nombre>`          una regla que dispara compras (momentum, contagio, reddit, noticias, wiki, caída)

Aristas:
- token → narrativa      `pertenece`  (por palabras clave en nombre, símbolo, descripción y categorías)
- fuente → token/narr.   `menciona`
- token ↔ token          `comueve`    (correlación de retornos por hora, medida SOLO en entrenamiento)
- señal → narrativa      `impulsa`    peso = crédito: retorno medio NETO de costos de las compras
                                      que disparó esa señal en esa narrativa, encogido hacia 0
                                      cuando hay pocas muestras. Se aprende en entrenamiento y se
                                      vuelve a medir fuera de muestra (eso es lo que "aprende").

La relación noticia/meme → precio es exactamente la arista `impulsa`: si las subidas de
atención de una narrativa (noticias, Wikipedia, Reddit) fueron seguidas de subidas netas
de sus tokens en entrenamiento, la arista gana peso; si no, se apaga.

Costos (altos en memecoins, y se cobran siempre):
- comisión del DEX (0,25 % por lado por defecto),
- impacto de precio de un pool x·y=k: tamaño / (liquidez/2), con la liquidez histórica
  estimada como liquidez_hoy · sqrt(precio_t / precio_hoy),
- slippage extra por latencia (0,5 % por lado), y gaps en los stops,
- priority fee + propina Jito fija por transacción (0,10 USD por defecto).

Honestidad (léelo):
- Sesgo de supervivencia: el universo histórico son tokens VIVOS hoy. La mayoría de los
  memecoins mueren o son rug pulls y no están en los datos. Por eso el informe compara la
  estrategia contra entradas AL AZAR en los mismos tokens (que también se benefician del
  sesgo) y da la tasa de rug que bastaría para borrar la ganancia.
- Los filtros anti-rug (mint/freeze authority, concentración de holders, honeypot) usan
  el estado ACTUAL del token, no el de la fecha simulada.
- Dentro de muestra siempre se ve mejor. Las cifras que cuentan son las de fuera de muestra.
"""
from __future__ import annotations

import argparse
import json
import math
import random
import re
import sys
import time
from bisect import bisect_right
from dataclasses import dataclass, field, asdict
from pathlib import Path
from statistics import fmean, pstdev

H = 3600

# ================================================================ narrativas (memes)
NARRATIVAS: dict[str, dict] = {
    "perros": {"claves": ["dog", "doge", "inu", "shib", "wif", "bonk", "puppy", "pup", "shiba", "dawg", "woof",
                          "corgi", "chihuahua", "perro", "mstr dog", "floki"],
               "gdelt": '(dogecoin OR "dog meme" OR "shiba inu")', "wiki": ["Dogecoin", "Shiba_Inu"]},
    "gatos": {"claves": ["cat", "popcat", "mew", "meow", "kitty", "kitten", "nyan", "gato", "michi", "purr"],
              "gdelt": '("cat meme" OR popcat OR "cat coin")', "wiki": ["Cats_and_the_Internet"]},
    "ranas": {"claves": ["pepe", "frog", "pepe", "kek", "ribbit", "toad"],
              "gdelt": '("pepe the frog" OR "pepe coin")', "wiki": ["Pepe_the_Frog"]},
    "ia": {"claves": ["ai", "agent", "gpt", "neural", "bot", "llm", "agi", "goat", "zerebro", "fartcoin",
                      "virtual", "aixbt", "griffain", "eliza", "swarm", "arc", "terminal", "grok", "claude",
                      "openai", "deepseek", "robot", "android"],
           "gdelt": '("AI agent" OR "artificial intelligence" crypto)',
           "wiki": ["Artificial_intelligence", "ChatGPT"]},
    "politica": {"claves": ["trump", "maga", "melania", "biden", "kamala", "president", "usa", "america", "vote",
                            "milei", "barron", "potus", "election", "doge gov"],
                 "gdelt": '(Trump crypto OR "memecoin" Trump OR "Trump coin")',
                 "wiki": ["Donald_Trump", "$Trump"]},
    "elon": {"claves": ["elon", "musk", "tesla", "spacex", "mars", "x.com", "grok", "kekius"],
             "gdelt": '("Elon Musk" crypto OR "Musk" dogecoin)', "wiki": ["Elon_Musk"]},
    "famosos": {"claves": ["kanye", "ye ", "drake", "snoop", "tate", "iggy", "caitlyn", "hawk", "tuah",
                           "mother", "celebrity", "rapper", "jenner"],
                "gdelt": '(celebrity memecoin OR "celebrity coin")', "wiki": ["Hawk_Tuah_girl"]},
    "animales": {"claves": ["moo deng", "moodeng", "hippo", "pnut", "peanut", "squirrel", "monkey", "ape",
                            "chill guy", "penguin", "pengu", "bear", "bull", "fish", "duck", "goat", "pig",
                            "rabbit", "hamster"],
                 "gdelt": '("Moo Deng" OR "viral animal" OR "Peanut the squirrel")', "wiki": ["Moo_Deng"]},
    "cultura_internet": {"claves": ["wojak", "chad", "giga", "based", "moon", "lol", "meme", "troll", "sigma",
                                    "brainrot", "skibidi", "rizz", "npc", "fart", "butt", "retard", "aura",
                                    "useless", "chillguy", "michi", "ponke", "mog", "boden", "billy"],
                         "gdelt": '(memecoin OR "meme coin")', "wiki": ["Internet_meme", "Memecoin"]},
    "solana": {"claves": ["sol", "solana", "jup", "pump", "phantom", "saga", "sonic"],
               "gdelt": '(Solana memecoin OR "pump.fun")', "wiki": ["Solana_(blockchain_platform)", "Pump.fun"]},
}
GENERICA = "memes_general"  # todo token cae aquí además de sus narrativas específicas


def _tokens_texto(*partes: str) -> str:
    return " " + re.sub(r"[^a-z0-9.$ ]+", " ", " ".join(p or "" for p in partes).lower()) + " "


def narrativas_de(symbol: str, name: str = "", info: dict | None = None) -> list[str]:
    info = info or {}
    texto = _tokens_texto(symbol, name, info.get("name") or "", info.get("description") or "",
                          " ".join(info.get("categories") or []))
    sym = (symbol or "").lower().lstrip("$")
    out = []
    for nid, cfg in NARRATIVAS.items():
        for c in cfg["claves"]:
            c = c.lower()
            # palabras cortas: solo palabra completa; largas: subcadena (p. ej. "popcat" contiene "cat")
            if (len(c) <= 3 and re.search(rf"(?<![a-z0-9]){re.escape(c)}(?![a-z0-9])", texto)) or \
               (len(c) > 3 and c in texto) or (len(c) > 2 and c in sym):
                out.append(nid)
                break
    return out + [GENERICA]


# ================================================================ datos alineados por hora
@dataclass
class Token:
    mint: str
    pool: str
    symbol: str
    liq_now: float
    t0: int                       # índice global de la primera vela
    close: list[float]
    high: list[float]
    low: list[float]
    open: list[float]
    vol: list[float]
    created_ts: int | None = None
    info: dict = field(default_factory=dict)
    narrativas: list[str] = field(default_factory=list)
    reddit: list[int] = field(default_factory=list)   # timestamps de posts

    def idx(self, t: int) -> int | None:
        k = t - self.t0
        return k if 0 <= k < len(self.close) else None


@dataclass
class Mercado:
    ts0: int                      # timestamp de la hora índice 0
    n: int                        # número de horas
    tokens: list[Token]
    gdelt: dict[str, list[list[float]]] = field(default_factory=dict)
    wiki: dict[str, list[list[float]]] = field(default_factory=dict)
    reddit_narr: dict[str, list[int]] = field(default_factory=dict)  # posts por narrativa (memes)

    def hora(self, t: int) -> int:
        return self.ts0 + t * H


def armar_mercado(universo: list[dict], velas: dict[str, list[list[float]]], info: dict[str, dict],
                  reddit: dict[str, list[int]] | None = None, gdelt=None, wiki=None,
                  min_horas: int = 72) -> Mercado:
    """Alinea velas de distintos pools en una rejilla horaria común (huecos = sin operaciones:
    se repite el cierre con volumen 0)."""
    reddit = reddit or {}
    todos = [r[0] for v in velas.values() for r in v]
    if not todos:
        raise ValueError("no hay velas")
    ts0 = (min(todos) // H) * H
    n = (max(todos) // H) * H // H - ts0 // H + 1
    toks = []
    for u in universo:
        v = velas.get(u["pool"]) or []
        if len(v) < min_horas:
            continue
        por_hora = {int(r[0]) // H * H: r for r in v}
        a = min(por_hora)
        b = max(por_hora)
        o, h, l, c, vo = [], [], [], [], []
        last = None
        for ts in range(a, b + H, H):
            r = por_hora.get(ts)
            if r is None:
                o.append(last); h.append(last); l.append(last); c.append(last); vo.append(0.0)
            else:
                oo, hh, ll, cc, vv = (float(x) for x in r[1:6])
                if cc <= 0 or oo <= 0:
                    cc = oo = hh = ll = last or max(cc, oo, 1e-12)
                o.append(oo); h.append(max(hh, oo, cc)); l.append(max(min(ll, oo, cc), 1e-15)); c.append(cc)
                vo.append(vv)
                last = cc
        tk = Token(mint=u["mint"], pool=u["pool"], symbol=u.get("symbol") or "?",
                   liq_now=float(u.get("liquidity_usd") or 0), t0=(a - ts0) // H, close=c, high=h, low=l,
                   open=o, vol=vo, created_ts=u.get("created_ts"), info=info.get(u["mint"]) or {},
                   reddit=sorted(reddit.get(u["mint"]) or []))
        tk.narrativas = narrativas_de(tk.symbol, u.get("name") or "", tk.info)
        toks.append(tk)
    return Mercado(ts0=ts0, n=n, tokens=toks, gdelt=gdelt or {}, wiki=wiki or {})


# ================================================================ anti-rug
def _revocado(x) -> bool | None:
    if x is None:
        return None
    s = str(x).strip().lower()
    if s in ("", "no", "false", "none", "null", "0", "revoked", "renounced"):
        return True
    return False


def filtro_antirug(tk: Token, max_top10: float = 50.0, min_liq_hoy: float = 30_000) -> tuple[bool, str]:
    i = tk.info
    if _revocado(i.get("mint_authority")) is False:
        return False, "mint authority activa (pueden imprimir más tokens)"
    if _revocado(i.get("freeze_authority")) is False:
        return False, "freeze authority activa (pueden congelar tu saldo)"
    hp = i.get("is_honeypot")
    if hp is True or str(hp).lower() in ("yes", "true"):
        return False, "honeypot"
    top10 = i.get("top10_pct")
    if top10 is not None and top10 > max_top10:
        return False, f"top 10 holders con {top10:.0f} %"
    dev = i.get("dev_pct")
    if dev is not None and dev > 10:
        return False, f"el creador tiene {dev:.0f} %"
    if tk.liq_now < min_liq_hoy:
        return False, f"liquidez hoy {tk.liq_now:,.0f} USD"
    return True, "ok"


# ================================================================ costos y ejecución
@dataclass
class Costos:
    fee_dex: float = 0.0025        # por lado
    slip_extra: float = 0.005      # por lado (latencia, MEV, sandwich)
    fee_fijo_usd: float = 0.10     # priority fee + propina Jito por transacción
    max_impacto: float = 0.02      # no entrar si el impacto estimado supera esto

    def liquidez(self, tk: Token, k: int) -> float:
        cn = tk.close[-1]
        return tk.liq_now * math.sqrt(max(tk.close[k], 1e-18) / max(cn, 1e-18)) if tk.liq_now > 0 else 0.0

    def impacto(self, tk: Token, k: int, usd: float) -> float:
        L = self.liquidez(tk, k)
        return 1.0 if L <= 0 else usd / (L / 2)


@dataclass
class Salidas:
    tp: float = 0.6        # take profit
    sl: float = 0.25       # stop loss
    horas: int = 24        # salida por tiempo

    def tag(self) -> str:
        return f"tp{self.tp:g}_sl{self.sl:g}_h{self.horas}"


def simular_trade(tk: Token, k_decision: int, usd: float, sal: Salidas, cost: Costos) -> tuple[float, int] | None:
    """Compra a la apertura de la vela siguiente a la decisión. Devuelve (retorno neto, k_salida)."""
    k = k_decision + 1
    if k >= len(tk.close) or usd <= 0:
        return None
    imp_in = cost.impacto(tk, k, usd)
    if imp_in > cost.max_impacto:
        return None
    entrada = tk.open[k] * (1 + cost.slip_extra) * (1 + imp_in)
    stop, meta = entrada * (1 - sal.sl), entrada * (1 + sal.tp)
    fin = min(len(tk.close) - 1, k + sal.horas)
    salida, ks = tk.close[fin], fin
    for j in range(k, fin + 1):
        o = tk.open[j] if j > k else entrada
        if tk.low[j] <= stop:              # si toca stop y meta en la misma vela, se asume el stop
            salida, ks = (min(o, stop) if j > k else stop), j
            break
        if tk.high[j] >= meta:
            salida, ks = (max(o, meta) if j > k else meta), j
            break
    imp_out = cost.impacto(tk, ks, usd * salida / entrada)
    neto_precio = salida * (1 - cost.slip_extra) * (1 - min(imp_out, 0.9)) / entrada
    bruto = usd * neto_precio * (1 - cost.fee_dex) * (1 - cost.fee_dex)
    neto = bruto - 2 * cost.fee_fijo_usd
    return neto / usd - 1, ks


# ================================================================ rasgos y señales
def _ret(c: list[float], k: int, h: int) -> float:
    return c[k] / c[k - h] - 1 if k - h >= 0 and c[k - h] > 0 else 0.0


def _poisson_z(eventos: list[int], hasta_ts: int, ventana: int, base: int) -> float:
    """z de conteos: eventos en (hasta-ventana, hasta] contra la media de las `base` ventanas previas."""
    if not eventos:
        return 0.0
    def cuenta(a, b):
        return bisect_right(eventos, b) - bisect_right(eventos, a)
    actual = cuenta(hasta_ts - ventana, hasta_ts)
    previas = cuenta(hasta_ts - ventana * (base + 1), hasta_ts - ventana) / base
    return (actual - previas) / math.sqrt(previas + 1.0)


def _serie_z(serie: list[list[float]], hasta_ts: int, retardo: int, base: int) -> float:
    """z del último punto publicado (ts + retardo <= hasta_ts) contra los `base` anteriores."""
    if not serie:
        return 0.0
    ts = [p[0] for p in serie]
    k = bisect_right(ts, hasta_ts - retardo) - 1
    if k < base:
        return 0.0
    prev = [p[1] for p in serie[k - base:k]]
    sd = pstdev(prev) or 1e-9
    return (serie[k][1] - fmean(prev)) / sd


SEÑALES = ("momentum", "contagio", "reddit", "reddit_narrativa", "noticias", "wiki", "caida")


@dataclass
class Umbrales:
    mom: float = 0.15          # retorno 6 h
    vol_rel: float = 2.0       # volumen 6 h / media 72 h
    calor: float = 0.12        # retorno medio 6 h de vecinos/narrativa
    reddit_z: float = 3.0
    noticias_z: float = 2.0
    wiki_z: float = 2.0
    caida: float = -0.30       # retorno 24 h (rebote)


class Grafo:
    """Grafo de memecoins: nodos y aristas (con crédito aprendido)."""

    def __init__(self, m: Mercado):
        self.m = m
        self.nodos: dict[str, dict] = {}
        self.aristas: list[dict] = []
        self.vecinos: dict[str, list[tuple[int, float]]] = {}
        self.credito: dict[tuple[str, str], dict] = {}   # (señal, narrativa) -> {media, n, peso}
        for i, tk in enumerate(m.tokens):
            self.nodos[f"token:{tk.mint}"] = {"tipo": "token", "symbol": tk.symbol, "liq_hoy": tk.liq_now}
            for n in tk.narrativas:
                self.nodos.setdefault(f"narrativa:{n}", {"tipo": "narrativa"})
                self.aristas.append({"de": f"token:{tk.mint}", "a": f"narrativa:{n}", "tipo": "pertenece"})
            if tk.reddit:
                self.nodos[f"fuente:reddit:{tk.mint}"] = {"tipo": "fuente", "posts": len(tk.reddit)}
                self.aristas.append({"de": f"fuente:reddit:{tk.mint}", "a": f"token:{tk.mint}", "tipo": "menciona"})
        for n in m.gdelt:
            self.nodos[f"fuente:gdelt:{n}"] = {"tipo": "fuente", "puntos": len(m.gdelt[n])}
            self.aristas.append({"de": f"fuente:gdelt:{n}", "a": f"narrativa:{n}", "tipo": "menciona"})
        for n, cfg in NARRATIVAS.items():
            for art in cfg.get("wiki", []):
                if art in m.wiki:
                    self.nodos[f"fuente:wiki:{art}"] = {"tipo": "fuente", "dias": len(m.wiki[art])}
                    self.aristas.append({"de": f"fuente:wiki:{art}", "a": f"narrativa:{n}", "tipo": "menciona"})
        for s in SEÑALES:
            self.nodos[f"señal:{s}"] = {"tipo": "señal"}
        self.miembros: dict[str, list[int]] = {}
        for i, tk in enumerate(m.tokens):
            for n in tk.narrativas:
                self.miembros.setdefault(n, []).append(i)

    # ---- aristas de co-movimiento (solo con datos de entrenamiento)
    def aprender_comovimiento(self, t_fin: int, min_corr: float = 0.3, k: int = 5) -> None:
        rets = []
        for tk in self.m.tokens:
            r = {}
            for t in range(max(tk.t0 + 1, 0), min(t_fin, tk.t0 + len(tk.close))):
                j = t - tk.t0
                if tk.close[j - 1] > 0:
                    r[t] = math.log(tk.close[j] / tk.close[j - 1])
            rets.append(r)
        self.vecinos = {}
        self.aristas = [a for a in self.aristas if a["tipo"] != "comueve"]
        for i, ri in enumerate(rets):
            cands = []
            for j, rj in enumerate(rets):
                if i == j:
                    continue
                comun = ri.keys() & rj.keys()
                if len(comun) < 200:
                    continue
                xs = [ri[t] for t in comun]
                ys = [rj[t] for t in comun]
                sx, sy = pstdev(xs), pstdev(ys)
                if sx == 0 or sy == 0:
                    continue
                mx, my = fmean(xs), fmean(ys)
                c = fmean([(x - mx) * (y - my) for x, y in zip(xs, ys)]) / (sx * sy)
                if c >= min_corr:
                    cands.append((j, c))
            cands.sort(key=lambda z: -z[1])
            mint = self.m.tokens[i].mint
            self.vecinos[mint] = cands[:k]
            for j, c in cands[:k]:
                self.aristas.append({"de": f"token:{mint}", "a": f"token:{self.m.tokens[j].mint}",
                                     "tipo": "comueve", "peso": round(c, 3)})

    # ---- rasgos en la hora t (decisión al cierre de la vela t)
    def calor(self, i: int, t: int) -> float:
        tk = self.m.tokens[i]
        pesos, vals = [], []
        for n in tk.narrativas:
            if n == GENERICA:
                continue
            for j in self.miembros.get(n, []):
                if j == i:
                    continue
                kj = self.m.tokens[j].idx(t)
                if kj is not None and kj >= 6:
                    pesos.append(1.0); vals.append(_ret(self.m.tokens[j].close, kj, 6))
        for j, c in self.vecinos.get(tk.mint, []):
            kj = self.m.tokens[j].idx(t)
            if kj is not None and kj >= 6:
                pesos.append(c); vals.append(_ret(self.m.tokens[j].close, kj, 6))
        if not pesos:
            return 0.0
        return sum(p * v for p, v in zip(pesos, vals)) / sum(pesos)

    def disparos(self, i: int, t: int, u: Umbrales) -> list[str]:
        tk = self.m.tokens[i]
        k = tk.idx(t)
        if k is None or k < 72:
            return []
        out = []
        r6, r24 = _ret(tk.close, k, 6), _ret(tk.close, k, 24)
        v6 = sum(tk.vol[k - 5:k + 1])
        v72 = sum(tk.vol[k - 77:k - 5]) / 12 if k >= 77 else 0
        if r6 >= u.mom and v72 > 0 and v6 / v72 >= u.vol_rel:
            out.append("momentum")
        cal = self.calor(i, t)
        if cal >= u.calor and r6 < cal / 2:
            out.append("contagio")
        ts = self.m.hora(t) + H  # fin de la vela t
        if tk.reddit and _poisson_z(tk.reddit, ts, 24 * H, 7) >= u.reddit_z:
            out.append("reddit")
        if r24 <= u.caida:
            out.append("caida")
        for n in [x for x in tk.narrativas if x != GENERICA]:
            ev = self.m.reddit_narr.get(n)
            if ev and _poisson_z(ev, ts, 24 * H, 7) >= u.reddit_z:
                out.append("reddit_narrativa")
                break
        espec = [n for n in tk.narrativas if n != GENERICA]
        for n in espec or [GENERICA]:
            if n in self.m.gdelt and _serie_z(self.m.gdelt[n], ts, H, 7 * 24 * 4) >= u.noticias_z:
                out.append("noticias")
                break
        for n in espec:
            if any(_serie_z(self.m.wiki.get(a, []), ts, 2 * 86400, 28) >= u.wiki_z
                   for a in NARRATIVAS.get(n, {}).get("wiki", [])):
                out.append("wiki")
                break
        return out

    def eventos(self, t_ini: int, t_fin: int, u: Umbrales, enfriar: int = 24) -> list[tuple[int, int, list[str]]]:
        """(t, i, señales) con a lo sumo un evento por token cada `enfriar` horas."""
        ev = []
        for i, tk in enumerate(self.m.tokens):
            ultimo = -10 ** 9
            for t in range(max(t_ini, tk.t0 + 72), min(t_fin, tk.t0 + len(tk.close) - 1)):
                if t - ultimo < enfriar:
                    continue
                s = self.disparos(i, t, u)
                if s:
                    ev.append((t, i, s))
                    ultimo = t
        ev.sort()
        return ev

    # ---- crédito de las aristas señal → narrativa (aprendizaje)
    def aprender_credito(self, eventos, sal: Salidas, cost: Costos, usd: float = 10.0, encoger: float = 20.0,
                         min_n: int = 8) -> None:
        acum: dict[tuple[str, str], list[float]] = {}
        for t, i, señales in eventos:
            tk = self.m.tokens[i]
            r = simular_trade(tk, tk.idx(t), usd, sal, cost)
            if r is None:
                continue
            for s in señales:
                for n in tk.narrativas:
                    acum.setdefault((s, n), []).append(r[0])
        self.credito = {}
        for (s, n), xs in acum.items():
            media = fmean(xs)
            peso = len(xs) * media / (len(xs) + encoger) if len(xs) >= min_n else 0.0
            self.credito[(s, n)] = {"media": media, "n": len(xs), "peso": peso,
                                    "acierto": sum(x > 0 for x in xs) / len(xs)}

    def puntaje(self, i: int, señales: list[str]) -> float:
        tk = self.m.tokens[i]
        tot = 0.0
        for s in señales:
            espec = [self.credito.get((s, n), {}).get("peso", 0.0) for n in tk.narrativas
                     if n != GENERICA and self.credito.get((s, n), {}).get("n", 0) >= 8]
            w = max(espec) if espec else self.credito.get((s, GENERICA), {}).get("peso", 0.0)
            tot += w
        return tot

    def exportar(self) -> dict:
        aristas = list(self.aristas)
        for (s, n), c in sorted(self.credito.items()):
            aristas.append({"de": f"señal:{s}", "a": f"narrativa:{n}", "tipo": "impulsa",
                            "peso": round(c["peso"], 4), "media": round(c["media"], 4), "n": c["n"],
                            "acierto": round(c["acierto"], 3)})
        return {"nodos": self.nodos, "aristas": aristas}


# ================================================================ cartera simulada
@dataclass
class Resultado:
    capital_ini: float
    capital_fin: float
    caida_max: float
    trades: list[dict]

    @property
    def retorno(self) -> float:
        return self.capital_fin / self.capital_ini - 1

    def resumen(self) -> dict:
        rs = [t["ret"] for t in self.trades]
        media = fmean(rs) if rs else 0.0
        return {"retorno": round(self.retorno, 4), "capital_final": round(self.capital_fin, 2),
                "caida_max": round(self.caida_max, 4), "operaciones": len(rs),
                "acierto": round(sum(r > 0 for r in rs) / len(rs), 3) if rs else None,
                "ret_medio_trade": round(media, 4),
                "mejor": round(max(rs), 3) if rs else None, "peor": round(min(rs), 3) if rs else None,
                # probabilidad de rug por operación que dejaría el trade medio en cero
                "rug_que_borra_ganancia": round(media / (1 + media), 4) if media > 0 else 0.0}


def simular_cartera(g: Grafo, eventos, sal: Salidas, cost: Costos, capital: float = 100.0,
                    frac: float = 0.2, max_pos: int = 4, umbral: float = 0.0,
                    elegir=None) -> Resultado:
    """Recorre los eventos en orden. `elegir(t, i, señales) -> bool` sustituye al puntaje (para el azar)."""
    caja = capital
    abiertas: list[tuple[int, float, float]] = []  # (t_salida, usd, ret)
    trades = []
    pico, caida = capital, 0.0
    for t, i, señales in eventos:
        for pos in [p for p in abiertas if p[0] <= t]:
            caja += pos[1] * (1 + pos[2])
            abiertas.remove(pos)
        eq = caja + sum(p[1] for p in abiertas)  # posiciones abiertas a costo (aprox.)
        pico = max(pico, eq)
        caida = max(caida, 1 - eq / pico if pico > 0 else 0)
        if len(abiertas) >= max_pos:
            continue
        ok = elegir(t, i, señales) if elegir else g.puntaje(i, señales) > umbral
        if not ok:
            continue
        usd = min(frac * eq, caja)
        if usd < 5 * cost.fee_fijo_usd + 1:
            continue
        tk = g.m.tokens[i]
        r = simular_trade(tk, tk.idx(t), usd, sal, cost)
        if r is None:
            continue
        ret, ks = r
        caja -= usd
        abiertas.append((tk.t0 + ks, usd, ret))
        trades.append({"t": g.m.hora(t), "symbol": tk.symbol, "señales": señales, "usd": round(usd, 2),
                       "ret": round(ret, 4), "horas": ks - tk.idx(t)})
    for p in abiertas:
        caja += p[1] * (1 + p[2])
    pico = max(pico, caja)
    caida = max(caida, 1 - caja / pico)
    return Resultado(capital, caja, caida, trades)


def comprar_y_mantener(m: Mercado, idx_tokens: list[int], t_ini: int, t_fin: int, cost: Costos,
                       capital: float = 100.0) -> float:
    vivos = [i for i in idx_tokens if m.tokens[i].idx(t_ini) is not None and m.tokens[i].idx(t_fin - 1) is not None]
    if not vivos:
        return 0.0
    usd = capital / len(vivos)
    tot = 0.0
    for i in vivos:
        tk = m.tokens[i]
        a, b = tk.idx(t_ini), tk.idx(t_fin - 1)
        r = tk.close[b] / tk.close[a] * (1 - cost.slip_extra) ** 2 * (1 - cost.fee_dex) ** 2
        tot += usd * r - 2 * cost.fee_fijo_usd
    return tot / capital - 1


# ================================================================ experimento completo
REJILLA_SALIDAS = [Salidas(tp, sl, h) for tp in (0.3, 0.6, 1.0) for sl in (0.15, 0.3) for h in (6, 24, 72)]


def experimento(m: Mercado, frac_entreno: float = 0.6, capital: float = 100.0, cost: Costos | None = None,
                u: Umbrales | None = None, azar_reps: int = 200, semilla: int = 7,
                aplicar_antirug: bool = True, min_liq_hoy: float = 30_000, log=print) -> dict:
    cost = cost or Costos()
    u = u or Umbrales()
    excluidos = {}
    if aplicar_antirug:
        keep = []
        for tk in m.tokens:
            ok, motivo = filtro_antirug(tk, min_liq_hoy=min_liq_hoy)
            if ok:
                keep.append(tk)
            else:
                excluidos[tk.symbol] = motivo
        m = Mercado(m.ts0, m.n, keep, m.gdelt, m.wiki, m.reddit_narr)
    t_corte = int(m.n * frac_entreno)
    g = Grafo(m)
    log(f"Tokens tras anti-rug: {len(m.tokens)} (excluidos {len(excluidos)}); horas {m.n}, "
        f"corte en {time.strftime('%Y-%m-%d', time.gmtime(m.hora(t_corte)))}")
    g.aprender_comovimiento(t_corte)
    # purga: ningún trade de entrenamiento puede usar velas del tramo de prueba
    horizonte = max(s.horas for s in REJILLA_SALIDAS) + 1
    ev_tr = g.eventos(0, t_corte - horizonte, u)
    ev_te = g.eventos(t_corte, m.n, u)
    log(f"Eventos: entrenamiento {len(ev_tr)}, prueba {len(ev_te)}")

    # 1) elegir salidas y aprender crédito SOLO con entrenamiento
    mejor = None
    for sal in REJILLA_SALIDAS:
        g.aprender_credito(ev_tr, sal, cost)
        res = simular_cartera(g, ev_tr, sal, cost, capital)
        score = math.log(max(res.capital_fin, 1e-6) / capital) - 0.5 * res.caida_max
        if mejor is None or score > mejor[0]:
            mejor = (score, sal, dict(g.credito), res)
    _, sal, credito, res_tr = mejor
    g.credito = credito
    log(f"Salidas elegidas en entrenamiento: {sal.tag()}")

    # 2) fuera de muestra: mismas reglas, sin reajustar
    res_te = simular_cartera(g, ev_te, sal, cost, capital)

    # 3) azar: mismas oportunidades, mismas salidas, entrar con la misma probabilidad
    elegidos_tr = len(res_tr.trades) / max(1, len(ev_tr))
    p_entrar = max(0.02, min(1.0, len(res_te.trades) / max(1, len(ev_te)) or elegidos_tr))
    rng = random.Random(semilla)
    azar = sorted(simular_cartera(g, ev_te, sal, cost, capital,
                                  elegir=lambda *_: rng.random() < p_entrar).retorno for _ in range(azar_reps))
    pct = sum(a < res_te.retorno for a in azar) / len(azar) if azar else None
    # azar puro: momentos al azar sin ninguna señal (control del sesgo de supervivencia)
    todos_te = [(t, i, ["azar"]) for i, tk in enumerate(m.tokens)
                for t in range(max(t_corte, tk.t0 + 72), min(m.n, tk.t0 + len(tk.close) - 1), 24)]
    todos_te.sort()
    azar_puro = sorted(simular_cartera(g, todos_te, sal, cost, capital,
                                       elegir=lambda *_: rng.random() < 0.15).retorno for _ in range(50))
    bh = comprar_y_mantener(m, list(range(len(m.tokens))), t_corte, m.n, cost, capital)

    # 4) crédito fuera de muestra de cada señal (¿lo aprendido se sostiene?)
    g2 = Grafo(m)
    g2.vecinos = g.vecinos
    g2.aprender_credito(ev_te, sal, cost, min_n=1, encoger=0)
    cred = []
    for (s, n), c in sorted(credito.items(), key=lambda z: -z[1]["peso"]):
        fuera = g2.credito.get((s, n), {})
        cred.append({"señal": s, "narrativa": n, "n_entreno": c["n"], "media_entreno": round(c["media"], 4),
                     "peso": round(c["peso"], 4), "n_prueba": fuera.get("n", 0),
                     "media_prueba": round(fuera["media"], 4) if fuera else None})

    porn = {}
    for tk in m.tokens:
        for n in tk.narrativas:
            porn[n] = porn.get(n, 0) + 1
    def _fecha(t):
        return time.strftime("%Y-%m-%d", time.gmtime(m.hora(t)))
    return {
        "periodo": {"inicio": _fecha(0), "corte": _fecha(t_corte), "fin": _fecha(m.n - 1)},
        "tokens": len(m.tokens), "excluidos_antirug": excluidos, "tokens_por_narrativa": porn,
        "salidas": asdict(sal), "costos": asdict(cost),
        "dentro_de_muestra": res_tr.resumen(),
        "fuera_de_muestra": res_te.resumen(),
        "azar_mismas_oportunidades": {"mediana": round(azar[len(azar) // 2], 4) if azar else None,
                                      "p10": round(azar[len(azar) // 10], 4) if azar else None,
                                      "p90": round(azar[9 * len(azar) // 10], 4) if azar else None,
                                      "percentil_estrategia": pct},
        "azar_sin_señal": {"mediana": round(azar_puro[len(azar_puro) // 2], 4) if azar_puro else None},
        "comprar_y_mantener_fuera": round(bh, 4),
        "credito_aristas": cred,
        "trades_fuera": res_te.trades[-30:],
        "grafo": g.exportar(),
    }


# ================================================================ carga desde disco
def cargar_mercado(carpeta: Path, recolectados: bool = False) -> Mercado:
    from .memes_datos import _load
    if recolectados:
        import sqlite3
        db = sqlite3.connect(carpeta / "recolector.db")
        universo = [{"mint": a, "pool": b, "symbol": c, "liquidity_usd": d or 0, "created_ts": e}
                    for a, b, c, d, e in db.execute("SELECT mint, pool, symbol, liq_inicial, created_ts FROM nacimientos")]
        sub = "velas_recolectados"
    else:
        universo = _load(carpeta / "universo.json.gz", [])
        sub = "velas"
    velas = {u["pool"]: _load(carpeta / sub / f"{u['pool']}.json.gz", []) for u in universo
             if (carpeta / sub / f"{u['pool']}.json.gz").exists()}
    if recolectados:  # liquidez "hoy" = la del último cierre disponible estimada por la inicial
        for u in universo:
            v = velas.get(u["pool"])
            if v:
                u["liquidity_usd"] = (u["liquidity_usd"] or 0) * math.sqrt(max(v[-1][4], 1e-18) / max(v[0][1], 1e-18))
    from .memes_datos import menciones
    info = _load(carpeta / "info.json.gz", {}) or {}
    posts = [p for lista in (_load(carpeta / "reddit_posts.json.gz", {}) or {}).values() for p in lista]
    reddit = {u["mint"]: menciones(posts, u.get("symbol") or "", (info.get(u["mint"]) or {}).get("name") or "")
              for u in universo} if posts else {}
    m = armar_mercado(universo, velas, info, reddit, _load(carpeta / "gdelt.json.gz", {}) or {},
                      _load(carpeta / "wiki.json.gz", {}) or {})
    m.reddit_narr = reddit_por_narrativa(posts)
    return m


def reddit_por_narrativa(posts: list[list]) -> dict[str, list[int]]:
    """Momentos de posts cuyo título toca cada narrativa de meme (perros, gatos, IA, Trump...)."""
    out: dict[str, list[int]] = {}
    for ts, titulo, *_ in posts:
        texto = _tokens_texto(titulo)
        for n, cfg in NARRATIVAS.items():
            if any((len(c) <= 3 and re.search(rf"(?<![a-z0-9]){re.escape(c)}(?![a-z0-9])", texto)) or
                   (len(c) > 3 and c in texto) for c in cfg["claves"]):
                out.setdefault(n, []).append(ts)
    return {n: sorted(v) for n, v in out.items()}


def informe_md(r: dict) -> str:
    d, f = r["dentro_de_muestra"], r["fuera_de_muestra"]
    az = r["azar_mismas_oportunidades"]
    lin = [f"# Memecoins Solana con grafo: {r['periodo']['inicio']} → {r['periodo']['fin']}", "",
           f"Corte entrenamiento/prueba: {r['periodo']['corte']}. Tokens: {r['tokens']} "
           f"(excluidos por anti-rug: {len(r['excluidos_antirug'])}). Salidas: {r['salidas']}.", "",
           "| | Dentro de muestra | Fuera de muestra |", "| --- | --- | --- |"]
    for k in ("retorno", "caida_max", "operaciones", "acierto", "ret_medio_trade", "rug_que_borra_ganancia"):
        lin.append(f"| {k} | {d[k]} | {f[k]} |")
    lin += ["", f"Azar con las mismas oportunidades (fuera): mediana {az['mediana']}, p10 {az['p10']}, p90 {az['p90']}; "
            f"la estrategia supera al {az['percentil_estrategia']} de los sorteos.",
            f"Azar sin señal: mediana {r['azar_sin_señal']['mediana']}. Comprar y mantener (fuera): "
            f"{r['comprar_y_mantener_fuera']}.", "", "## Aristas señal → narrativa (crédito)", "",
            "| señal | narrativa | n entreno | media entreno | peso | n prueba | media prueba |",
            "| --- | --- | --- | --- | --- | --- | --- |"]
    for c in r["credito_aristas"][:25]:
        lin.append(f"| {c['señal']} | {c['narrativa']} | {c['n_entreno']} | {c['media_entreno']} | {c['peso']} | "
                   f"{c['n_prueba']} | {c['media_prueba']} |")
    return "\n".join(lin) + "\n"


# ================================================================ CLI
def main(argv=None) -> int:
    from . import memes_datos as md
    ap = argparse.ArgumentParser(prog="trader-memes", description="Bot de memecoins en Solana con grafo (solo simulación)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("descargar", help="baja universo, velas, info anti-rug, Reddit, noticias y Wikipedia")
    d.add_argument("--dias", type=int, default=180)
    d.add_argument("--paginas", type=int, default=10)
    d.add_argument("--max-tokens", type=int, default=150)
    d.add_argument("--min-liq", type=float, default=20_000)
    d.add_argument("--sin-reddit", action="store_true")
    d.add_argument("--sin-noticias", action="store_true")
    b = sub.add_parser("backtest", help="entrena en el primer tramo y prueba fuera de muestra")
    b.add_argument("--capital", type=float, default=100.0)
    b.add_argument("--entreno", type=float, default=0.6)
    b.add_argument("--fee-fijo", type=float, default=0.10, help="USD por transacción (priority fee + Jito)")
    b.add_argument("--slip", type=float, default=0.005)
    b.add_argument("--sin-antirug", action="store_true")
    b.add_argument("--recolectados", action="store_true", help="usar el universo del recolector (sin sesgo)")
    b.add_argument("--salida", default="")
    r = sub.add_parser("recolectar", help="registra pools nuevos según nacen (universo sin sesgo)")
    r.add_argument("--minutos", type=int, default=15)
    r.add_argument("--vueltas", type=int, default=0)
    c = sub.add_parser("completar", help="baja velas de los tokens recolectados, vivos o muertos")
    c.add_argument("--dias-min", type=float, default=2)
    a = ap.parse_args(argv)
    carpeta = md.data_dir()
    if a.cmd == "descargar":
        md.descargar_todo(a.dias, a.paginas, a.max_tokens, a.min_liq, not a.sin_reddit, not a.sin_noticias)
    elif a.cmd == "backtest":
        m = cargar_mercado(carpeta, a.recolectados)
        res = experimento(m, a.entreno, a.capital, Costos(fee_fijo_usd=a.fee_fijo, slip_extra=a.slip),
                          aplicar_antirug=not a.sin_antirug,
                          # en el universo recolectado la liquidez "hoy" es una estimación: no se filtra por ella
                          min_liq_hoy=0 if a.recolectados else 30_000)
        out = Path(a.salida) if a.salida else carpeta / "resultado_memes.json"
        out.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")
        md_txt = informe_md(res)
        out.with_suffix(".md").write_text(md_txt, encoding="utf-8")
        print(md_txt)
        print(f"Guardado en {out} y {out.with_suffix('.md')}")
    elif a.cmd == "recolectar":
        md.recolectar(a.minutos, a.vueltas)
    elif a.cmd == "completar":
        print(f"{md.completar_recolectados(a.dias_min)} tokens con velas")
    return 0


if __name__ == "__main__":
    sys.exit(main())
