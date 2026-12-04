import math
import random

from doblegrafo.memes import (Costos, Grafo, Mercado, Salidas, Token, Umbrales, armar_mercado, experimento,
                              filtro_antirug, narrativas_de, simular_trade)

H = 3600


def _velas(seed, n=900, drift=0.0, t0=1_700_000_000):
    rng = random.Random(seed)
    p, out = 1.0, []
    for k in range(n):
        o = p
        p *= math.exp(drift + rng.gauss(0, 0.04))
        out.append([t0 + k * H, o, max(o, p) * 1.01, min(o, p) * 0.99, p, rng.uniform(1e3, 1e4)])
    return out


def _mercado(n_tok=6):
    uni, velas = [], {}
    for i in range(n_tok):
        sym = ["DOGWIF", "POPCAT", "PEPE2", "AIBOT", "TRUMPY", "XYZ"][i % 6]
        uni.append({"mint": f"m{i}", "pool": f"p{i}", "symbol": sym, "liquidity_usd": 500_000})
        velas[f"p{i}"] = _velas(i)
    info = {f"m{i}": {"mint_authority": "no", "freeze_authority": "no", "top10_pct": 20} for i in range(n_tok)}
    return armar_mercado(uni, velas, info)


def test_narrativas():
    assert "perros" in narrativas_de("WIF", "dogwifhat")
    assert "gatos" in narrativas_de("POPCAT")
    assert "ia" in narrativas_de("GOAT", "Goatseus Maximus", {"description": "an AI agent meme"})
    assert narrativas_de("ZZZQ")[-1] == "memes_general"
    assert "ia" not in narrativas_de("RAIN")  # 'ai' corto solo como palabra completa


def test_antirug():
    tk = Token("m", "p", "X", 100_000, 0, [1], [1], [1], [1], [1], info={"mint_authority": "SomeKey"})
    assert filtro_antirug(tk)[0] is False
    tk.info = {"mint_authority": "no", "freeze_authority": None, "top10_pct": 80}
    assert "top 10" in filtro_antirug(tk)[1]
    tk.info["top10_pct"] = 10
    assert filtro_antirug(tk)[0]


def test_trade_cobra_costos_y_stop():
    m = _mercado(1)
    tk = m.tokens[0]
    # precio plano: el trade debe perder exactamente los costos
    n = len(tk.close)
    tk.open = tk.close = tk.high = tk.low = [1.0] * n
    r, _ = simular_trade(tk, 100, 10.0, Salidas(0.5, 0.2, 5), Costos())
    assert -0.06 < r < -0.02  # slippage + fees + 0,20 USD fijos sobre 10 USD
    # caída con gap: se llena por debajo del stop
    tk.open = [1.0] * n; tk.close = [1.0] * n; tk.high = [1.0] * n; tk.low = [1.0] * n
    tk.open[103] = tk.low[103] = tk.close[103] = tk.high[103] = 0.5
    r, ks = simular_trade(tk, 100, 10.0, Salidas(0.5, 0.2, 10), Costos())
    assert ks == 103 and r < -0.45


def test_impacto_bloquea_pools_chicos():
    m = _mercado(1)
    tk = m.tokens[0]
    tk.liq_now = 500
    assert simular_trade(tk, 100, 50.0, Salidas(), Costos()) is None


def test_experimento_sin_futuro_y_azar():
    m = _mercado(6)
    r = experimento(m, azar_reps=20, log=lambda *_: None)
    assert r["tokens"] == 6
    assert "percentil_estrategia" in r["azar_mismas_oportunidades"]
    # el crédito se aprende solo con eventos anteriores al corte
    corte = int(m.n * 0.6)
    g = Grafo(m)
    ev = g.eventos(0, corte, Umbrales())
    assert all(t < corte for t, _, _ in ev)
    tipos = {a["tipo"] for a in r["grafo"]["aristas"]}
    assert "pertenece" in tipos


def test_menciones_y_narrativas_reddit():
    from doblegrafo.memes import reddit_por_narrativa
    from doblegrafo.memes_datos import menciones
    posts = [[1, "$wif to the moon", 3], [2, "bonk vs wif", 1], [3, "swift update", 0], [4, "new ai agent coin", 5],
             [5, "my cat coin popcat", 2]]
    assert menciones(posts, "WIF") == [1]               # 'wif' corto: solo con $
    assert menciones(posts, "BONK") == [2]
    rn = reddit_por_narrativa(posts)
    assert rn["ia"] == [4] and rn["gatos"] == [5]


def test_universo_sin_acciones_ni_stables():
    from doblegrafo.memes_datos import Pool, es_memecoin_candidato
    mk = lambda s: Pool("p", "m", s, s, "raydium", None, 1e6, 1e6, 1e6)
    assert not es_memecoin_candidato(mk("NVDAx"))
    assert not es_memecoin_candidato(mk("syrupUSDC"))
    assert not es_memecoin_candidato(mk("ZEC"))
    assert es_memecoin_candidato(mk("BONK")) and es_memecoin_candidato(mk("Fartcoin"))


def test_salida_escalonada_y_montecarlo():
    from doblegrafo.memes_estrategias import Salida, kelly, montecarlo, trade
    m = _mercado(1)
    tk = m.tokens[0]
    n = len(tk.close)
    tk.open = [1.0] * n; tk.close = [1.0] * n; tk.high = [1.0] * n; tk.low = [1.0] * n
    for j in range(101, 110):  # sube a x5 y luego se desploma
        tk.open[j] = tk.close[j] = tk.low[j] = tk.high[j] = 5.0
    for j in range(110, n):
        tk.open[j] = tk.close[j] = tk.low[j] = tk.high[j] = 0.5
    r, _ = trade(tk, 99, 10.0, Salida("escalonada", 0, 0.3, 100, 0.3), Costos())
    assert r > 1.5  # vendió tramos en x2 y x4 y el resto con trailing antes del desplome
    assert kelly([-0.3, -0.3, 1.0]) > 0 and kelly([-0.1, -0.2]) == 0
    mc = montecarlo([1.0, -0.5], 50, 1.0, reps=500)
    assert 0 <= mc["p_x100"] <= 1 and mc["p_ruina90"] > 0.3
