"""Descarga de datos para el bot de memecoins en Solana (solo APIs públicas y gratuitas).

Fuentes:
- GeckoTerminal (sin clave, ~30 llamadas/min): universo de pools, velas OHLCV por
  hora y datos del token (mint/freeze authority, holders, descripción, gt_score).
- Reddit histórico vía arctic-shift (sin clave): menciones del símbolo o nombre.
- GDELT DOC 2.0 (sin clave): volumen de noticias por narrativa.
- Wikipedia pageviews (sin clave): atención diaria a temas de cada narrativa.

Todo se guarda comprimido en una carpeta (por defecto `~/.trader/memes`) para no
llenar el disco: unas pocas decenas de MB para ~150 tokens y 6 meses de velas.

Aviso de sesgo: el universo histórico sale de los pools que EXISTEN HOY. Los tokens
que murieron o fueron rug pull no aparecen, así que cualquier backtest sobre esta
historia está inflado. `recolectar` registra pools nuevos a medida que nacen, para
construir con el tiempo un universo sin sesgo de supervivencia.
"""
from __future__ import annotations

import gzip
from http.client import HTTPException as _HTTPException
import json
import os
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

GT = "https://api.geckoterminal.com/api/v2"
ARCTIC = "https://arctic-shift.photon-reddit.com/api/posts/search"
GDELT = "https://api.gdeltproject.org/api/v2/doc/doc"
WIKI = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user"
UA = "grafo-research/0.1"
STABLE_OR_MAJOR = {"SOL", "WSOL", "USDC", "USDT", "JUP", "JTO", "PYTH", "RAY", "ORCA", "MSOL", "JITOSOL",
                   "BSOL", "WBTC", "CBBTC", "WETH", "ETH", "BTC", "USDS", "PYUSD", "EURC", "USD1", "INF",
                   "HNT", "RENDER", "W", "KMNO", "DRIFT", "TNSR", "ZBTC", "SSOL", "JUPSOL", "USDE", "FDUSD",
                   "ZEC", "HYPE", "JLP", "XRP", "SUI", "BNB", "LINK", "GLDX", "USDG", "MET", "CLOUD"}
# DEX donde viven los memecoins de Solana (ids de GeckoTerminal; se ignoran los que no existan)
MEME_DEXES = ("pumpswap", "pump-fun", "raydium", "raydium-clmm", "raydium-cpmm", "meteora", "meteora-damm-v2",
              "meteora-dbc", "orca", "raydium-launchlab", "letsbonk-fun", "boop-fun", "moonshot", "bags-fm")


def data_dir() -> Path:
    p = Path(os.environ.get("MEMES_DATOS", Path.home() / ".trader" / "memes")).expanduser()
    p.mkdir(parents=True, exist_ok=True)
    return p


# ================================================================ HTTP con límite de ritmo
class Http:
    def __init__(self, pause: float = 6.0, retries: int = 5, timeout: float = 30):
        self.pause, self.retries, self.timeout = pause, retries, timeout
        self._last: dict[str, float] = {}
        self.calls = 0
        import threading
        self._lock = threading.Lock()  # el bot y el recolector comparten el límite de ritmo

    def get_json(self, url: str, params: dict | None = None, data: dict | None = None):
        if params:
            url = url + ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        host = urllib.parse.urlparse(url).netloc
        for attempt in range(self.retries):
            with self._lock:
                wait = self.pause - (time.time() - self._last.get(host, 0))
                if wait > 0:
                    time.sleep(wait)
                self._last[host] = time.time()
            body = json.dumps(data).encode() if data is not None else None
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA, "Accept": "application/json",
                                                                  **({"Content-Type": "application/json"} if body else {})})
            try:
                self.calls += 1
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    raw = r.read()
                    return json.loads(raw.decode("utf-8")) if raw.strip() else None
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    return None
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries - 1:
                    time.sleep(30 * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, _HTTPException,
                    json.JSONDecodeError):
                # incluye RemoteDisconnected (el servidor cierra la conexión sin responder)
                if attempt < self.retries - 1:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise
        return None


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(obj, f, separators=(",", ":"))
    tmp.replace(path)


def _load(path: Path, default=None):
    if not path.exists():
        return default
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def _iso_to_ts(s: str | None) -> int | None:
    if not s:
        return None
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _f(x) -> float | None:
    try:
        return None if x is None else float(x)
    except (TypeError, ValueError):
        return None


# ================================================================ universo de pools
@dataclass
class Pool:
    pool: str
    mint: str
    symbol: str
    name: str
    dex: str
    created_ts: int | None
    liquidity_usd: float | None
    volume_24h: float | None
    fdv_usd: float | None
    origen: str = ""
    extra: dict = field(default_factory=dict)


def parse_pool(item: dict, origen: str = "") -> Pool | None:
    a = item.get("attributes", {})
    rel = item.get("relationships", {})
    base_id = (((rel.get("base_token") or {}).get("data") or {}).get("id") or "")
    quote_id = (((rel.get("quote_token") or {}).get("data") or {}).get("id") or "")
    dex = (((rel.get("dex") or {}).get("data") or {}).get("id") or "")
    name = a.get("name") or ""
    base_sym = name.split(" / ")[0].strip() if " / " in name else name
    quote_sym = name.split(" / ")[1].split(" ")[0].strip() if " / " in name else ""
    if not base_id.startswith("solana_"):
        return None
    if quote_sym.upper() not in {"SOL", "WSOL", "USDC", "USDT", ""}:
        return None  # pares token/token raros: se descartan
    vol = a.get("volume_usd") or {}
    return Pool(pool=a.get("address") or item.get("id", "").replace("solana_", ""),
                mint=base_id.replace("solana_", ""), symbol=base_sym, name=base_sym, dex=dex,
                created_ts=_iso_to_ts(a.get("pool_created_at")), liquidity_usd=_f(a.get("reserve_in_usd")),
                volume_24h=_f(vol.get("h24")), fdv_usd=_f(a.get("fdv_usd")), origen=origen,
                extra={k: a.get(k) for k in ("locked_liquidity_percentage", "market_cap_usd") if k in a})


def es_memecoin_candidato(p: Pool) -> bool:
    sym = p.symbol.lstrip("$")
    if sym.upper() in STABLE_OR_MAJOR or "USD" in sym.upper():
        return False  # stablecoins y mayores
    if len(sym) >= 3 and sym.endswith("x") and sym[:-1].isupper():
        return False  # acciones tokenizadas (NVDAx, TSLAx, AMZNx, ...)
    return True


def descargar_universo(http: Http, paginas: int = 10, dexes=MEME_DEXES, min_liq: float = 20_000) -> list[Pool]:
    """Pools de memecoins hoy activos (¡sesgo de supervivencia!), deduplicados por mint
    quedándose con el pool más líquido."""
    vistos: dict[str, Pool] = {}

    def add(items, origen):
        for it in items or []:
            p = parse_pool(it, origen)
            if p and es_memecoin_candidato(p) and (p.liquidity_usd or 0) >= min_liq:
                q = vistos.get(p.mint)
                if q is None or (p.liquidity_usd or 0) > (q.liquidity_usd or 0):
                    vistos[p.mint] = p

    fuentes = [("networks/solana/pools", {"sort": "h24_volume_usd_desc"}, "top_volumen"),
               ("networks/solana/trending_pools", {"duration": "24h"}, "tendencia")]
    fuentes += [(f"networks/solana/dexes/{d}/pools", {"sort": "h24_volume_usd_desc"}, f"dex:{d}") for d in dexes]
    for ruta, params, origen in fuentes:
        for page in range(1, paginas + 1):
            try:
                j = http.get_json(f"{GT}/{ruta}", {**params, "page": page})
            except urllib.error.HTTPError as e:
                print(f"  {ruta} página {page}: HTTP {e.code}")
                break
            items = (j or {}).get("data") or []
            if not items:
                break
            add(items, origen)
        print(f"  {origen}: {len(vistos)} tokens acumulados")
    return sorted(vistos.values(), key=lambda p: -(p.volume_24h or 0))


def descargar_info_tokens(http: Http, mints: list[str]) -> dict[str, dict]:
    """Datos anti-rug y descripción del token (estado ACTUAL, no histórico)."""
    out: dict[str, dict] = {}
    for m in mints:
        j = http.get_json(f"{GT}/networks/solana/tokens/{m}/info")
        a = ((j or {}).get("data") or {}).get("attributes") or {}
        holders = a.get("holders") or {}
        dist = holders.get("distribution_percentage") or {}
        out[m] = {"name": a.get("name"), "symbol": a.get("symbol"),
                  "description": (a.get("description") or "")[:600],
                  "twitter": a.get("twitter_handle"), "websites": a.get("websites") or [],
                  "categories": (a.get("categories") or []) + (a.get("gt_category_ids") or []), "gt_score": _f(a.get("gt_score")),
                  "mint_authority": a.get("mint_authority"), "freeze_authority": a.get("freeze_authority"),
                  "is_honeypot": a.get("is_honeypot"),
                  "holders": holders.get("count"), "top10_pct": _f(dist.get("top_10")),
                  "dev_pct": _f(a.get("developer_holding_percentage"))}
    return out


def descargar_velas(http: Http, pool: str, timeframe: str = "hour", desde_ts: int | None = None,
                    max_paginas: int = 8) -> list[list[float]]:
    """Velas [ts, o, h, l, c, v] en USD del token base, ordenadas de más antigua a más nueva."""
    filas: dict[int, list[float]] = {}
    before = None
    for _ in range(max_paginas):
        params = {"aggregate": 1, "limit": 1000, "currency": "usd", "token": "base"}
        if before:
            params["before_timestamp"] = before
        try:
            j = http.get_json(f"{GT}/networks/solana/pools/{pool}/ohlcv/{timeframe}", params)
        except urllib.error.HTTPError as e:
            print(f"    velas {pool[:8]}…: HTTP {e.code}")
            break
        lista = ((((j or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list")) or []
        if not lista:
            break
        for row in lista:
            filas[int(row[0])] = [int(row[0])] + [float(x) for x in row[1:6]]
        oldest = min(int(r[0]) for r in lista)
        if before is not None and oldest >= before:
            break
        before = oldest
        if desde_ts and oldest <= desde_ts:
            break
        if len(lista) < 1000:
            break
    return [filas[k] for k in sorted(filas)]


# ================================================================ atención: Reddit, GDELT, Wikipedia
SUBREDDITS = ("solana", "memecoins", "CryptoMoonShots", "SatoshiStreetBets", "solanamemecoins", "pumpfun")


def descargar_reddit_sub(http: Http, sub: str, desde_ts: int, hasta_ts: int, max_paginas: int = 2000) -> list[list]:
    """Todos los posts de un subreddit en el rango: [created_utc, título en minúsculas, score].
    (La búsqueda por palabra de arctic-shift da 0 o timeout; se filtra en local.)"""
    out: list[list] = []
    after = desde_ts
    for _ in range(max_paginas):
        j = None
        for intento in range(4):  # arctic-shift devuelve 422 "Timeout" de forma intermitente
            try:
                j = http.get_json(ARCTIC, {"subreddit": sub, "after": after, "before": hasta_ts, "limit": 100,
                                           "sort": "asc", "fields": "created_utc,title,score"})
                break
            except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError) as e:
                print(f"    reddit {sub}: {getattr(e, 'code', e)} (intento {intento + 1})")
                time.sleep(5 * (intento + 1))
        if j is None:  # la ventana sigue fallando: saltar 6 h en vez de abandonar el subreddit
            after += 6 * 3600
            if after >= hasta_ts:
                break
            continue
        data = j.get("data") or []
        if not data:
            break
        for d in data:
            if d.get("created_utc"):
                out.append([int(d["created_utc"]), (d.get("title") or "")[:200].lower(), int(d.get("score") or 0)])
        nuevo = max(int(d.get("created_utc") or 0) for d in data) + 1
        if len(data) < 100 or nuevo <= after:
            break
        after = nuevo
    return out


def menciones(posts: list[list], symbol: str, name: str = "") -> list[int]:
    """Momentos de posts cuyo título menciona el token: '$SYM' siempre; 'sym' como palabra si tiene ≥4
    letras; el nombre si tiene ≥5 letras. Símbolos cortos o genéricos dan falsos positivos."""
    import re as _re
    sym = (symbol or "").lower().lstrip("$")
    pats = []
    if sym:
        pats.append(_re.escape("$" + sym) + r"(?![a-z0-9])")
        if len(sym) >= 4:
            pats.append(r"(?<![a-z0-9$])" + _re.escape(sym) + r"(?![a-z0-9])")
    nm = (name or "").lower().strip()
    if len(nm) >= 5 and nm != sym:
        pats.append(r"(?<![a-z0-9])" + _re.escape(nm) + r"(?![a-z0-9])")
    if not pats:
        return []
    rx = _re.compile("|".join(pats))
    return sorted(p[0] for p in posts if rx.search(p[1]))


def descargar_gdelt(http: Http, consulta: str, timespan: str = "3months") -> list[list[float]]:
    """Serie [ts, volumen] de artículos de noticias que coinciden con la consulta (fracción del total)."""
    try:
        j = http.get_json(GDELT, {"query": consulta, "mode": "timelinevol", "format": "json", "timespan": timespan})
    except urllib.error.HTTPError as e:
        print(f"    gdelt '{consulta}': HTTP {e.code}")
        return []
    out = []
    for serie in (j or {}).get("timeline") or []:
        for punto in serie.get("data") or []:
            d = punto.get("date", "")
            try:
                ts = int(datetime.strptime(d, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp())
            except ValueError:
                continue
            out.append([ts, float(punto.get("value") or 0)])
    return sorted(out)


def descargar_wiki(http: Http, articulo: str, desde: str, hasta: str) -> list[list[float]]:
    """Visitas diarias [ts_dia, vistas] (YYYYMMDD)."""
    try:
        j = http.get_json(f"{WIKI}/{urllib.parse.quote(articulo)}/daily/{desde}/{hasta}")
    except urllib.error.HTTPError as e:
        print(f"    wiki {articulo}: HTTP {e.code}")
        return []
    out = []
    for it in (j or {}).get("items") or []:
        ts = int(datetime.strptime(it["timestamp"][:8], "%Y%m%d").replace(tzinfo=timezone.utc).timestamp())
        out.append([ts, float(it.get("views") or 0)])
    return out


# ================================================================ descarga completa
def descargar_todo(dias: int = 180, paginas: int = 10, max_tokens: int = 150, min_liq: float = 20_000,
                   reddit: bool = True, noticias: bool = True, carpeta: Path | None = None,
                   http: Http | None = None) -> Path:
    from .memes import NARRATIVAS, narrativas_de  # evitar import circular

    carpeta = carpeta or data_dir()
    http = http or Http()
    ahora = int(time.time())
    desde = ahora - dias * 86400
    print(f"Carpeta de datos: {carpeta}")

    print("1/5 Universo de pools (solo los que siguen vivos: sesgo de supervivencia)")
    pools = descargar_universo(http, paginas=paginas, min_liq=min_liq)[:max_tokens]
    _save(carpeta / "universo.json.gz", [p.__dict__ for p in pools])
    print(f"  {len(pools)} tokens")

    print("2/5 Datos del token (anti-rug)")
    info = _load(carpeta / "info.json.gz", {}) or {}
    faltan = [p.mint for p in pools if p.mint not in info]
    info.update(descargar_info_tokens(http, faltan))
    _save(carpeta / "info.json.gz", info)

    print("3/5 Velas por hora")
    for i, p in enumerate(pools, 1):
        f = carpeta / "velas" / f"{p.pool}.json.gz"
        previas = _load(f, []) or []
        nuevas = descargar_velas(http, p.pool, "hour", desde_ts=desde,
                                 max_paginas=max(1, dias * 24 // 1000 + 1))
        unidas = {int(r[0]): r for r in previas}
        unidas.update({int(r[0]): r for r in nuevas})
        _save(f, [unidas[k] for k in sorted(unidas)])
        if i % 10 == 0:
            print(f"  {i}/{len(pools)} pools ({http.calls} llamadas)")

    if reddit:
        print("4/5 Reddit (arctic-shift): posts completos por subreddit, se cuentan menciones en local")
        red = _load(carpeta / "reddit_posts.json.gz", {}) or {}
        rhttp = Http(pause=1.5)
        for sub in SUBREDDITS:
            previos = red.get(sub) or []
            inicio = (max(p[0] for p in previos) + 1) if previos else desde
            nuevos = descargar_reddit_sub(rhttp, sub, inicio, ahora)
            red[sub] = previos + nuevos
            print(f"  r/{sub}: {len(red[sub])} posts")
            _save(carpeta / "reddit_posts.json.gz", red)

    if noticias:
        print("5/5 Noticias (GDELT) y Wikipedia por narrativa")
        gd = _load(carpeta / "gdelt.json.gz", {}) or {}
        wk = _load(carpeta / "wiki.json.gz", {}) or {}
        d0 = datetime.fromtimestamp(desde, timezone.utc).strftime("%Y%m%d")
        d1 = datetime.fromtimestamp(ahora, timezone.utc).strftime("%Y%m%d")
        gdelt_ok = None
        usadas = {n for p in pools for n in narrativas_de(p.symbol, p.name, (info.get(p.mint) or {}))}
        for n in sorted(usadas):
            cfg = NARRATIVAS.get(n)
            if not cfg:
                continue
            if cfg.get("gdelt") and gdelt_ok is not False:
                gd[n] = descargar_gdelt(http, cfg["gdelt"])
                gdelt_ok = bool(gd[n])  # GDELT a menudo devuelve {}: si falla una vez, no insistir
            for art in cfg.get("wiki", []):
                if art not in wk:
                    wk[art] = descargar_wiki(http, art, d0, d1)
        _save(carpeta / "gdelt.json.gz", gd)
        _save(carpeta / "wiki.json.gz", wk)
    tam = sum(f.stat().st_size for f in carpeta.rglob("*") if f.is_file())
    print(f"Listo: {http.calls} llamadas, {tam / 1e6:.1f} MB en {carpeta}")
    return carpeta


# ================================================================ recolector sin sesgo (hacia adelante)
RECOLECTOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS nacimientos (
    mint TEXT PRIMARY KEY, pool TEXT NOT NULL, symbol TEXT, dex TEXT, created_ts INTEGER,
    first_seen_ts INTEGER NOT NULL, liq_inicial REAL, fdv_inicial REAL, origen TEXT
);
CREATE TABLE IF NOT EXISTS fotos (
    mint TEXT NOT NULL, ts INTEGER NOT NULL, precio REAL, liq REAL, vol_h1 REAL,
    PRIMARY KEY (mint, ts)
);
"""


def recolectar(minutos: int = 15, vueltas: int = 0, carpeta: Path | None = None, http: Http | None = None) -> None:
    """Registra cada pool nuevo de Solana cuando aparece (y fotos de precio/liquidez de los
    ya vistos). Tras días o semanas, `trader-memes backtest --recolectados` usa este universo,
    que SÍ incluye los tokens que luego murieron."""
    carpeta = carpeta or data_dir()
    http = http or Http()
    db = sqlite3.connect(carpeta / "recolector.db")
    db.executescript(RECOLECTOR_SCHEMA)
    n = 0
    while True:
        ahora = int(time.time())
        nuevos = 0
        for ruta, origen in (("networks/solana/new_pools", "nuevo"),
                             ("networks/solana/dexes/pumpswap/pools?sort=pool_created_at_desc", "pumpswap")):
            for page in (1, 2, 3):
                try:
                    j = http.get_json(f"{GT}/{ruta}", {"page": page})
                except Exception as e:  # noqa: BLE001 — un fallo de red no debe matar el hilo del recolector
                    print(f"    recolector {origen} p{page}: {type(e).__name__}: {e}", flush=True)
                    break
                for it in (j or {}).get("data") or []:
                    p = parse_pool(it, origen)
                    if not p or not es_memecoin_candidato(p):
                        continue
                    cur = db.execute("INSERT OR IGNORE INTO nacimientos VALUES (?,?,?,?,?,?,?,?,?)",
                                     (p.mint, p.pool, p.symbol, p.dex, p.created_ts, ahora, p.liquidity_usd,
                                      p.fdv_usd, origen))
                    nuevos += cur.rowcount
                    a = it.get("attributes", {})
                    db.execute("INSERT OR IGNORE INTO fotos VALUES (?,?,?,?,?)",
                               (p.mint, ahora, _f(a.get("base_token_price_usd")), p.liquidity_usd,
                                _f((a.get("volume_usd") or {}).get("h1"))))
        db.commit()
        total = db.execute("SELECT COUNT(*) FROM nacimientos").fetchone()[0]
        print(f"{datetime.now():%Y-%m-%d %H:%M} +{nuevos} pools nuevos (total {total})", flush=True)
        n += 1
        if vueltas and n >= vueltas:
            break
        time.sleep(minutos * 60)


def completar_recolectados(dias_min: float = 2, carpeta: Path | None = None, http: Http | None = None,
                           max_tokens: int = 400) -> int:
    """Baja velas de los tokens recolectados con al menos `dias_min` días de vida (vivos o muertos)."""
    carpeta = carpeta or data_dir()
    http = http or Http()
    db = sqlite3.connect(carpeta / "recolector.db")
    db.executescript(RECOLECTOR_SCHEMA)
    lim = int(time.time() - dias_min * 86400)
    todas = db.execute("SELECT mint, pool FROM nacimientos WHERE first_seen_ts <= ? ORDER BY first_seen_ts",
                       (lim,)).fetchall()
    # primero se descartan los ya completados, luego se aplica el límite (si no, siempre serían los mismos)
    filas = [(a, b) for a, b in todas if not (carpeta / "velas_recolectados" / f"{b}.json.gz").exists()][:max_tokens]
    for mint, pool in filas:
        f = carpeta / "velas_recolectados" / f"{pool}.json.gz"
        if not f.exists():
            _save(f, descargar_velas(http, pool, "hour", max_paginas=2))
    return len(filas)
