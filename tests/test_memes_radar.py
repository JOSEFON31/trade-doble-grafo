import json

from doblegrafo.memes_radar import DIA, Escalera, Radar, avanzar


class FakeBot:
    def __init__(self):
        self.d = {"caja_usd": 100.0, "sol_usd": 150.0}
        self.eventos = []

    def get(self, k, d=None):
        return self.d.get(k, d)

    def put(self, k, v):
        self.d[k] = v

    def sumar_caja(self, d):
        self.d["caja_usd"] += d

    def caja(self):
        return self.d["caja_usd"]

    def equity(self):
        return self.d["caja_usd"]

    def evento(self, nivel, msg):
        self.eventos.append((nivel, msg))


class FakePF:
    def __init__(self):
        self.ganadoras = set()
        self.t = 0

    def get_json(self, url, params=None, data=None):
        if "/trades/all/" in url:
            mint = url.rsplit("/", 1)[-1]
            trades = [{"is_buy": True, "user": f"azar_{mint}", "timestamp": (self.t - 900) * 1000, "sol_amount": 1e9}]
            if mint in self.ganadoras:
                trades.append({"is_buy": True, "user": "W_lista", "timestamp": (self.t - 600) * 1000, "sol_amount": 2e9})
            else:
                trades.append({"is_buy": True, "user": "W_mala", "timestamp": (self.t - 600) * 1000, "sol_amount": 2e9})
            return trades
        return []


def coin(mint, mc, t, gana, complete=False):
    return {"mint": mint, "symbol": mint.upper()[:6], "name": "dog " + mint if gana else "zz " + mint,
            "creator": "C_bueno" if gana else f"C_{mint}", "created_timestamp": (t - 3600) * 1000,
            "twitter": "x" if gana else None, "website": "w" if gana else None, "telegram": None,
            "description": "a very good dog coin with community" if gana else "", "complete": complete,
            "usd_market_cap": mc}


def lote(r, pf, prefijo, n, t0):
    ganan = {f"{prefijo}{i}" for i in range(n) if i % 4 == 0}
    pf.ganadoras |= ganan
    pf.t = t0
    r.ciclo([coin(f"{prefijo}{i}", 31_000, t0, f"{prefijo}{i}" in ganan) for i in range(n)], ahora=t0)
    pf.t = t0 + 3600
    r.ciclo([coin(m, 450_000 if m in ganan else 1_500, t0 + 3600, m in ganan, complete=m in ganan)
             for m in (f"{prefijo}{i}" for i in range(n))], ahora=t0 + 3600)
    # a los 3 días los ganadores bajan: el trailing cierra lo que quedaba
    r.ciclo([coin(m, 150_000, t0 + 3 * DIA, True, True) for m in ganan], ahora=t0 + 3 * DIA)
    return ganan


def test_escalera():
    e = Escalera()
    pico, resto, cob, txs, mot = avanzar(1.0, 1.0, 1.0, 0.0, 2, 3.5, 3600, e)
    assert mot is None and abs(resto - 2 / 3) < 1e-9 and abs(cob - 1.0) < 1e-9
    pico, resto, cob, txs, mot = avanzar(1.0, pico, resto, cob, txs, 12.0, 7200, e)
    assert abs(resto - 1 / 3) < 1e-9 and abs(cob - 1.0 - 10 / 3) < 1e-9
    pico, resto, cob, txs, mot = avanzar(1.0, pico, resto, cob, txs, 5.0, 9000, e)
    assert mot == "trailing" and resto == 0 and cob > 5
    assert avanzar(1.0, 1.0, 1.0, 0.0, 2, 0.3, 100, e)[4] == "stop"


def test_radar_aprende_wallets_y_compra_solo_con_señal_activa(tmp_path):
    pf, bot = FakePF(), FakeBot()
    r = Radar(tmp_path, pf, bot)
    t = 1_800_000_000
    lote(r, pf, "a", 160, t)
    est = r.estado_json(t + 3600)
    assert est["entradas"] >= 160 and est["escapados"]  # los x10 aparecen aunque no compró
    assert not any(n == "COMPRA" for n, _ in bot.eventos)  # nada activo todavía: solo sombra
    r.aprender(t + 8 * DIA)  # maduran: autopsia + wallets + patrón
    w = {x["wallet"]: x for x in r.estado_json(t + 8 * DIA)["wallets"]}
    assert w["W_lista"]["ganadora"] == 1
    assert "W_mala" not in w or w["W_mala"]["ganadora"] == 0
    assert r.patron.lift is not None and len(r.patron.X) >= 100
    t2 = t + 9 * DIA
    lote(r, pf, "b", 160, t2)
    r.aprender(t2 + 4 * DIA)
    estados = {s["estrategia"]: s["estado"] for s in r.estado_json(t2 + 4 * DIA)["señales"]}
    assert estados.get("wallet_ganadora@30k") == "activa"
    assert estados.get("radar_base@30k") == "referencia"
    t3 = t2 + 5 * DIA
    lote(r, pf, "c", 20, t3)
    assert any(n == "COMPRA" for n, _ in bot.eventos)
    pos = r.estado_json(t3 + 3 * DIA)["pf_posiciones"]
    assert pos and all(p["usd"] <= 0.03 * 200 for p in pos)  # 3 % del capital (que creció en el test)
    assert sum(p["estado"] == "abierta" for p in pos) <= 6


def test_sombras_gt(tmp_path):
    r = Radar(tmp_path, FakePF(), None)
    r.sombra_gt("momentum", "m1", "AAA", "p1", 1.0, 1000)
    r.sombra_gt("momentum", "m1", "AAA", "p1", 1.0, 2000)  # enfriamiento: una por día
    assert r.pools_sombra_gt() == ["p1"]
    r.cerrar_sombras_gt({"p1": (4.5, 1e6)}, 5000)
    fila = r.db.execute("SELECT motivo, ret FROM sombra").fetchall()
    assert fila == [("toma de ganancia", fila[0][1])] and fila[0][1] > 3
