import base64
import sqlite3
import struct
import time

from doblegrafo import pump_curva
from doblegrafo.memes_radar import Radar, costo_ida_vuelta
from doblegrafo.memes_rapida import Rapida, ReglasRapida
from doblegrafo.pump_curva import Curvas, b58decode, b58encode, decodificar
from test_memes_radar import FakeBot, FakePF
from test_memes_rapida import FakeGT, pool_gt


def curva_b64(vt, vs, rs, completa=False, sup=10 ** 15):
    return base64.b64encode(b"\x17" * 8 + struct.pack("<5Q", vt, vs, 0, rs, sup) + bytes([completa]) + b"\0" * 157).decode()


def mint_b64(supply, dec=6):
    return base64.b64encode(b"\0" * 36 + struct.pack("<Q", supply) + bytes([dec, 1]) + b"\0" * 37).decode()


def test_base58_y_pda():
    m = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
    assert b58encode(b58decode(m)) == m and len(b58decode(m)) == 32
    a = pump_curva.curva_de("So11111111111111111111111111111111111111112")
    assert len(b58decode(a)) == 32 and not pump_curva._en_curva(b58decode(a))


def test_decodificar_usa_supply_del_mint():
    # curva inicial clásica: 30 SOL virtuales y 1.073 millones de millones de tokens
    d = decodificar(curva_b64(1_073_000_000 * 10 ** 6, 30 * 10 ** 9, 0), mint_b64(10 ** 15), 60.0)
    assert abs(d["mc"] - 30 / 1_073_000_000 * 1e9 * 60) < 1 and d["sol_real"] == 0
    doble = decodificar(curva_b64(1_073_000_000 * 10 ** 6, 30 * 10 ** 9, 0), mint_b64(2 * 10 ** 15), 60.0)
    assert abs(doble["mc"] - 2 * d["mc"]) < 1  # monedas de 2.000 millones de tokens (como Lone)


def test_curvas_lee_en_una_llamada():
    llamadas = []

    def post(url, cuerpo):
        llamadas.append(cuerpo)
        n = len(cuerpo["params"][0]) // 2
        return {"result": {"value": [{"data": [curva_b64(10 ** 15, 40 * 10 ** 9, 12 * 10 ** 9), "base64"]}] * n
                           + [{"data": [mint_b64(10 ** 15), "base64"]}] * n}}
    c = Curvas(post=post, url="x")
    out = c.leer(["Apump", "Bpump"], 60.0)
    assert len(llamadas) == 1 and set(out) == {"Apump", "Bpump"} and out["Apump"]["sol_real"] == 12


class FakeCurvas:
    def __init__(self, datos):
        self.datos = datos

    def leer(self, mints, sol_usd):
        return {m: self.datos[m] for m in mints if m in self.datos}


def test_rapida_no_compra_curva_sin_sol_real_y_usa_precio_del_contrato():
    db = sqlite3.connect(":memory:")
    gt = FakeGT()
    cur = FakeCurvas({"Lpump": {"sol_real": 0.0, "completa": False, "mc": 9000.0},
                      "Wpump": {"sol_real": 24.6, "completa": False, "mc": 9300.0}})
    r = Rapida(db, gt, ReglasRapida(activa=True), costo=costo_ida_vuelta, curvas=cur)
    ahora = int(time.time())
    for k in ("L", "W"):
        gt.pools[k] = pool_gt(k, f"{k}pump", 9000, 2000, 30, 10, 20, ahora - 300)
    r.ver_nuevos(list(gt.pools.values()), ahora)
    r.ciclo(ahora, 60.0)
    assert db.execute("SELECT mint, mc_in FROM rapida_pos").fetchall() == [("Wpump", 9300.0)]
    assert "SOL real" in r.estado_json()["reglas"]["entrada"]


def test_recien_nacida_no_compra_curva_vacia(tmp_path):
    cur = FakeCurvas({"Lpump": {"sol_real": 0.0, "completa": False, "mc": 31000.0},
                      "Wpump": {"sol_real": 40.0, "completa": False, "mc": 31000.0}})
    r = Radar(tmp_path, FakePF(), FakeBot(), curvas=cur)
    t = 1_800_000_000
    c = lambda m: {"mint": m, "symbol": m[:4], "name": m, "creator": "C", "usd_market_cap": 31_000,  # noqa: E731
                   "created_timestamp": int((t - 600) * 1000), "complete": False}
    r.ciclo([c("Lpump"), c("Wpump"), c("Xpump")], ahora=t)  # Xpump: sin dato de la curva
    assert [a["symbol"] for a in r.rn_estado_json()["abiertas"]] == ["Wpum"]


def test_si_helius_falla_usa_el_nodo_publico():
    urls = []

    def post(url, cuerpo):
        urls.append(url)
        if "helius" in url:
            raise OSError("429: sin créditos")
        return {"result": {"value": [{"data": [curva_b64(10 ** 15, 40 * 10 ** 9, 12 * 10 ** 9), "base64"]},
                                     {"data": [mint_b64(10 ** 15), "base64"]}]}}
    out = Curvas(post=post, url="https://mainnet.helius-rpc.com/?api-key=x").leer(["Apump"], 60.0)
    assert out["Apump"]["sol_real"] == 12 and urls[-1] == pump_curva.RPC_PUBLICO
