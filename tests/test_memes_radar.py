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
    ganan = {f"{prefijo}{i}pump" for i in range(n) if i % 4 == 0}
    pf.ganadoras |= ganan
    pf.t = t0
    r.ciclo([coin(f"{prefijo}{i}pump", 31_000, t0, f"{prefijo}{i}pump" in ganan) for i in range(n)], ahora=t0)
    pf.t = t0 + 3600
    r.ciclo([coin(m, 450_000 if m in ganan else 1_500, t0 + 3600, m in ganan, complete=m in ganan)
             for m in (f"{prefijo}{i}pump" for i in range(n))], ahora=t0 + 3600)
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


class FakeGT:
    def __init__(self):
        self.mc = 40_000.0
        self.urls = []

    def get_json(self, url, params=None, data=None):
        self.urls.append(url)
        pool = {"id": "solana_P1", "type": "pool",
                "attributes": {"address": "P1", "name": "GATO / SOL", "market_cap_usd": None,
                               "fdv_usd": str(self.mc), "pool_created_at": "2026-12-03T01:00:00Z"},
                "relationships": {"base_token": {"data": {"id": "solana_M1pump"}},
                                  "dex": {"data": {"id": "pump-fun"}}}}
        if "/new_pools" in url or "/dexes/" in url:
            return {"data": [pool]}
        if "/tokens/multi/" in url:
            return {"data": [{"attributes": {"address": "M1pump", "fdv_usd": str(self.mc)},
                              "relationships": {"top_pools": {"data": [{"id": "solana_P2"}]}}}],
                    "included": [{"id": "solana_P2", "relationships": {"dex": {"data": {"id": "pumpswap"}}}}]}
        if url.endswith("/trades"):
            return {"data": [{"attributes": {"kind": "buy", "tx_from_address": "W9",
                                             "block_timestamp": "2026-12-03T01:30:00Z", "volume_in_usd": "150"}}]}
        return None


def test_respaldo_geckoterminal(tmp_path):
    gt = FakeGT()
    r = Radar(tmp_path, FakePF(), FakeBot(), gt=gt)
    r.http.get_json = lambda url, params=None, data=None: None  # pump.fun caído (404)
    monedas = r.leer_pumpfun()
    assert [m["mint"] for m in monedas] == ["M1pump"] and monedas[0]["complete"] is False
    ahora = 1_796_266_800  # 2026-12-03 03:00 UTC
    assert r.ciclo(monedas, ahora=ahora) == 1  # entra al radar a 30k
    assert r.db.execute("SELECT wallet FROM wallet_compras").fetchall() == [("W9",)]
    ficha = json.loads(r.db.execute("SELECT ficha FROM radar").fetchone()[0])
    assert ficha["sin_datos_pf"] == 1 and ficha["creador_n"] == 0
    vaciado = Radar.normalizar({"mint": "M1pump", "usd_market_cap": 5e6, "complete": True, "_liq": "0.5"})
    assert vaciado["mc"] == 0.5  # le sacaron la liquidez: el salto no se puede cobrar
    gt.mc = 400_000.0  # sale del feed pero GeckoTerminal sigue viéndola, ya graduada
    r.refrescar_olvidadas(ahora + 3600, 150.0)
    fila = r.db.execute("SELECT mc, complete FROM pf_coins WHERE mint='M1pump'").fetchone()
    assert fila == (400_000.0, 1)
    assert r.db.execute("SELECT max_mult FROM radar").fetchone()[0] >= 10


def test_descarta_tokens_ajenos_y_fdv_absurdo(tmp_path):
    r = Radar(tmp_path, FakePF(), None)
    assert Radar.normalizar({"mint": "So1aNaRaro", "usd_market_cap": 40_000}) is None  # sin dato de liquidez
    trampa = {"mint": "HOPEraro", "usd_market_cap": 30_000, "complete": True, "_liq": "0.0002"}
    assert Radar.normalizar(trampa)["entra"] is False  # pool vacío: no entra al radar
    real = {"mint": "PQCraro", "usd_market_cap": 669_000, "complete": True, "_liq": "200000"}
    assert Radar.normalizar(real)["entra"] is True  # token de afuera con liquidez real (como PQC Panic)
    assert Radar.normalizar({"mint": "Xpump", "usd_market_cap": 5.4e9}) is None  # fdv roto
    assert Radar.normalizar({"mint": "Xpump", "usd_market_cap": 40_000})["mc"] == 40_000
    # lo que entró antes del filtro se borra al abrir la base
    r.db.execute("INSERT INTO pf_coins (mint, max_mc) VALUES ('HOPEraro', 3e9)")
    r.db.execute("INSERT INTO radar (mint, symbol, nivel, ts, mc) VALUES ('HOPEraro', 'HOPE', 30000, 1, 30000)")
    r.db.commit()
    r2 = Radar(tmp_path, FakePF(), None)
    assert r2.db.execute("SELECT COUNT(*) FROM radar").fetchone()[0] == 0


def test_momentum_se_apaga_si_pierde_en_sombra(tmp_path):
    r = Radar(tmp_path, FakePF(), None)
    t = 1_800_000_000
    for i in range(30):
        r.sombra_gt("momentum", f"m{i}", "X", f"p{i}", 1.0, t + i)
    r.cerrar_sombras_gt({f"p{i}": (0.5, 1e5) for i in range(30)}, t + 3600)  # todas al stop
    r.aprender(t + 7200)
    assert r.estado_señal("momentum") == "apagada"


def test_otros_lanzadores():
    def pool(dex, name, mint, liq):
        return {"attributes": {"address": "P", "name": name, "fdv_usd": "40000", "reserve_in_usd": liq,
                               "pool_created_at": "2026-12-03T01:00:00Z"},
                "relationships": {"base_token": {"data": {"id": f"solana_{mint}"}}, "dex": {"data": {"id": dex}}}}
    bonk = Radar.normalizar(Radar.desde_gt(pool("letsbonk-fun", "PERRO / SOL", "Xbonk", "8000")))
    assert bonk["entra"] and not bonk["complete"]  # curva de otro lanzador: entra aunque la liquidez sea baja
    ray = Radar.normalizar(Radar.desde_gt(pool("raydium", "GATO / SOL", "Xray", "500")))
    assert ray["entra"] is False  # graduada fuera de pump.fun sin liquidez real
    assert Radar.desde_gt(pool("raydium", "USDC / SOL", "Xusdc", "9e6")) is None


def test_solo_lanzamientos_nuevos(tmp_path):
    r = Radar(tmp_path, FakePF(), None)
    ahora = 1_800_000_000
    vieja = {"mint": "BOMEpump", "symbol": "BOME", "usd_market_cap": 31_000, "complete": True,
             "created_timestamp": ahora - 400 * DIA}
    assert r.ciclo([vieja], ahora=ahora) == 0  # moneda establecida: no es un lanzamiento
    assert Radar.normalizar({"mint": "SAFEx", "usd_market_cap": 6e7, "complete": False, "_liq": "1e6"}) is None
    near = {"attributes": {"address": "P", "name": "wNEAR / SOL", "fdv_usd": "9e6", "reserve_in_usd": "1e6"},
            "relationships": {"base_token": {"data": {"id": "solana_Xn"}}, "dex": {"data": {"id": "raydium"}}}}
    assert Radar.desde_gt(near) is None


def test_autopsia_pool_vaciado_es_muerta(tmp_path):
    r = Radar(tmp_path, FakePF(), None)
    t = 1_800_000_000
    r.db.execute("INSERT INTO pf_coins (mint, symbol, mc, complete) VALUES ('QTCx', 'QTC', 34, 1)")
    r.db.execute("INSERT INTO radar (mint, symbol, nivel, ts, mc, ficha, max_mult) "
                 "VALUES ('QTCx', 'QTC', 30000, ?, 30000, '{}', 27.7)", (t,))
    r.aprender(t + 4 * DIA)
    assert r.db.execute("SELECT etiqueta, max_mult FROM radar").fetchone() == ("muerta", 1.0)


def test_cartera_recien_nacida(tmp_path):
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000

    def c(mint, mc, edad_h=0.1, complete=False):
        return {"mint": mint, "symbol": mint[:4], "name": mint, "creator": "C", "usd_market_cap": mc,
                "created_timestamp": int((t - edad_h * 3600) * 1000), "complete": complete}
    # vieja (3 h) no entra; dos recién nacidas sí; una de fuera de pump.fun no
    r.ciclo([c("Vpump", 31_000, 3), c("Apump", 31_000), c("Bpump", 31_000)], ahora=t)
    est = r.rn_estado_json()
    assert len(est["abiertas"]) == 2 and abs(est["caja"] - 9.0) < 1e-9
    # A duplica: vende el 75 %; B cae a la mitad: stop
    r.ciclo([c("Apump", 70_000), c("Bpump", 14_000)], ahora=t + 600)
    est = r.rn_estado_json()
    assert [a["etapa"] for a in est["abiertas"]] == ["loteria"] and est["cerradas"] == 1
    # la lotería de A hace x100 y luego cae a la mitad: se cobra
    r.ciclo([c("Apump", 3_100_000, complete=True)], ahora=t + DIA)
    r.ciclo([c("Apump", 1_500_000, complete=True)], ahora=t + 2 * DIA)
    est = r.rn_estado_json()
    assert est["cerradas"] == 2 and est["total"] > 10 + 0.5 * 0.25 * 40  # la lotería pagó


def test_recien_nacida_exige_liquidez(tmp_path):
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000

    def c(mint, liq, complete=False):
        d = {"mint": mint, "symbol": mint[:4], "name": mint, "creator": "C", "usd_market_cap": 40_000,
             "created_timestamp": int((t - 60) * 1000), "complete": complete}
        if liq is not None:
            d["_liq"] = str(liq)
        return d
    # Metrav/SONWIZ: pool de PumpSwap casi vacío; graduada sin dato; curva sin dato y curva con liquidez sí entran
    r.ciclo([c("Mpump", 2_500), c("Gpump", None, complete=True), c("Cpump", None), c("Lpump", 9_000)], ahora=t)
    assert sorted(a["symbol"] for a in r.rn_estado_json()["abiertas"]) == ["Cpum", "Lpum"]


def test_recien_nacida_vende_todo_sin_actividad(tmp_path):
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000

    def c(mint, mc):
        return {"mint": mint, "symbol": mint[:4], "name": mint, "creator": "C", "usd_market_cap": mc,
                "created_timestamp": int((t - 600) * 1000), "complete": False}
    r.ciclo([c("Apump", 31_000), c("Bpump", 31_000)], ahora=t)
    quieta = {"complete": False, "mc": 33_000, "tx30": 3, "v30": 40.0}
    r.rn_actualizar({**quieta, "mint": "Apump"}, t + 10 * 60, 60.0)  # muy pronto: aún no
    assert len(r.rn_estado_json()["abiertas"]) == 2
    r.rn_actualizar({**quieta, "mint": "Apump"}, t + 31 * 60, 60.0)
    r.rn_actualizar({"mint": "Bpump", "complete": False, "mc": 33_000, "tx30": 80, "v30": 4000.0}, t + 31 * 60, 60.0)
    est = r.rn_estado_json()
    assert [a["symbol"] for a in est["abiertas"]] == ["Bpum"]
    assert est["ultimas"][0]["motivo"].startswith("sin actividad")
    # la lotería también se vende si la moneda se apaga
    r.rn_actualizar({"mint": "Bpump", "complete": False, "mc": 80_000, "tx30": 80, "v30": 9000.0}, t + 40 * 60, 60.0)
    assert r.rn_estado_json()["abiertas"][0]["etapa"] == "loteria"
    r.rn_actualizar({"mint": "Bpump", "complete": False, "mc": 80_000, "tx30": 2, "v30": 30.0}, t + 50 * 60, 60.0)
    assert r.rn_estado_json()["abiertas"] == []


def test_refresco_gt_lee_actividad_30_min(tmp_path):
    r = Radar(tmp_path, FakePF(), FakeBot())
    r.db.execute("INSERT INTO pf_coins (mint, symbol, mc, complete) VALUES ('Mpump', 'M', 30000, 0)")
    vistos = []
    r.rn_actualizar = lambda c, ahora, sol: vistos.append(c)

    class GT:
        def get_json(self, url, params=None):
            return {"data": [{"attributes": {"address": "Mpump", "fdv_usd": "35000"},
                              "relationships": {"top_pools": {"data": [{"id": "solana_P"}]}}}],
                    "included": [{"id": "solana_P", "relationships": {"dex": {"data": {"id": "pump-fun"}}},
                                  "attributes": {"reserve_in_usd": "9000", "volume_usd": {"m30": "420.5"},
                                                 "transactions": {"m30": {"buys": 7, "sells": 4}}}}]}
    r.gt = GT()
    r._refrescar_gt(["Mpump"], 1_800_000_000, 60.0)
    assert vistos and vistos[0]["tx30"] == 11 and vistos[0]["v30"] == 420.5


def test_recien_nacida_y_rapida_en_vivo(tmp_path):
    class Rel:
        def __init__(self):
            self.obs = {}

        def observar(self, fuente, mints):
            self.obs[fuente] = mints
    r = Radar(tmp_path, FakePF(), FakeBot())
    r.relampago = Rel()
    t = 1_800_000_000
    c = {"mint": "Apump", "symbol": "A", "name": "A", "creator": "C", "usd_market_cap": 31_000,
         "created_timestamp": int((t - 600) * 1000), "complete": False}
    r.ciclo([c], ahora=t)
    r.pedir_en_vivo()
    cb = r.relampago.obs["recien_nacida"]["Apump"]
    r._sol = 60.0
    vs = 30.0
    vt = vs / (70_000 / 60 / 1e9)  # el precio en vivo marca 70k: duplicó → vende el 75 %
    cb("Apump", vs, vt, t + 30)
    assert r.rn_estado_json()["abiertas"][0]["etapa"] == "loteria"


def test_recien_nacida_solo_en_curva_y_etapa_nueva(tmp_path):
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000
    c = lambda m, comp: {"mint": m, "symbol": m[:4], "name": m, "creator": "C", "usd_market_cap": 46_000,  # noqa: E731
                         "created_timestamp": int((t - 600) * 1000), "complete": comp, "_liq": "20000"}
    r.ciclo([c("Gpump", True), c("Cpump", False)], ahora=t)
    assert [a["symbol"] for a in r.rn_estado_json()["abiertas"]] == ["Cpum"]
    # una base vieja sin "etapa2": la caja vuelve a 10 y lo anterior queda como historial
    r.db.execute("DELETE FROM rn_estado WHERE k='etapa2'")
    r.db.execute("UPDATE rn_estado SET v=0.36 WHERE k='caja'")
    assert r.rn_caja() == 10 and r.rn_estado_json()["abiertas"] == []
