import sqlite3
import time

from doblegrafo.memes_radar import costo_ida_vuelta
from doblegrafo.memes_rapida import Rapida, ReglasRapida, leer_pool

SOL = 60.0


def pool_gt(addr, mint, mc, v5, b5, s5, u5, creado, dex="pump-fun", par="SOL"):
    return {"id": f"solana_{addr}",
            "attributes": {"address": addr, "name": f"TST / {par}", "market_cap_usd": None, "fdv_usd": str(mc),
                           "pool_created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(creado)),
                           "volume_usd": {"m5": str(v5)},
                           "transactions": {"m5": {"buys": b5, "sells": s5, "buyers": u5}}},
            "relationships": {"dex": {"data": {"id": dex}}, "base_token": {"data": {"id": f"solana_{mint}"}}}}


class FakeGT:
    def __init__(self):
        self.pools = {}
        self.llamadas = 0

    def get_json(self, url, q):
        self.llamadas += 1
        addrs = url.rsplit("/", 1)[-1].split(",")
        return {"data": [self.pools[a] for a in addrs if a in self.pools]}


def test_leer_pool_solo_curva_pumpfun_contra_sol():
    t = int(time.time()) - 300
    assert leer_pool(pool_gt("P", "Mpump", 9000, 2000, 30, 10, 20, t))["mc"] == 9000
    assert leer_pool(pool_gt("P", "Mpump", 9000, 2000, 30, 10, 20, t, dex="pumpswap")) is None
    assert leer_pool(pool_gt("P", "Mpump", 9000, 2000, 30, 10, 20, t, par="WBTC")) is None
    assert leer_pool(pool_gt("P", "Mxyz", 9000, 2000, 30, 10, 20, t)) is None
    assert abs(leer_pool(pool_gt("P", "Mpump", 9000, 2000, 30, 10, 20, t))["creado_ts"] - t) <= 1


def test_entra_por_volumen_y_sale_rapido():
    db = sqlite3.connect(":memory:")
    gt = FakeGT()
    r = Rapida(db, gt, ReglasRapida(activa=True), costo=costo_ida_vuelta)
    ahora = int(time.time())
    creado = ahora - 600
    # 1) recién vista, todavía sin volumen: no entra
    gt.pools["A"] = pool_gt("A", "Apump", 9000, 100, 3, 1, 3, creado)
    gt.pools["B"] = pool_gt("B", "Bpump", 30000, 5000, 60, 10, 40, creado)  # por encima de 25k: tarde
    gt.pools["C"] = pool_gt("C", "Cpump", 9000, 3000, 30, 40, 20, creado)   # más ventas que compras
    assert r.ver_nuevos(list(gt.pools.values()), ahora) == 3
    r.ciclo(ahora, SOL)
    assert gt.llamadas == 1
    assert db.execute("SELECT COUNT(*) FROM rapida_pos").fetchone()[0] == 0
    # 2) A se activa: 9500 USD, 2000 USD en 5 min, 30 compras de 20 wallets
    gt.pools["A"] = pool_gt("A", "Apump", 9500, 2000, 30, 10, 20, creado)
    r.ciclo(ahora + 90, SOL)
    assert db.execute("SELECT symbol FROM rapida_pos").fetchall() == [("TST",)]
    assert abs(r.caja() - 9.5) < 1e-9
    # 3) sube 60 %: vende todo con ganancia
    gt.pools["A"] = pool_gt("A", "Apump", 15200, 4000, 40, 20, 30, creado)
    r.ciclo(ahora + 180, SOL)
    est, motivo, cob = db.execute("SELECT estado, motivo, cobrado FROM rapida_pos").fetchone()
    assert est == "cerrada" and motivo.startswith("ganancia") and cob > 0.5
    assert r.caja() > 10.0
    # no vuelve a entrar en la misma moneda
    r.ciclo(ahora + 270, SOL)
    assert db.execute("SELECT COUNT(*) FROM rapida_pos").fetchone()[0] == 1
    js = r.estado_json()
    assert js["cerradas"] == 1 and js["ganadoras"] == 1


def test_stop_y_tiempo():
    db = sqlite3.connect(":memory:")
    gt = FakeGT()
    r = Rapida(db, gt, ReglasRapida(activa=True), costo=costo_ida_vuelta)
    ahora = int(time.time())
    for k in ("D", "E"):
        gt.pools[k] = pool_gt(k, f"{k}pump", 9000, 2000, 30, 10, 20, ahora - 300)
    r.ver_nuevos(list(gt.pools.values()), ahora)
    r.ciclo(ahora, SOL)
    assert db.execute("SELECT COUNT(*) FROM rapida_pos WHERE estado='abierta'").fetchone()[0] == 2
    gt.pools["D"] = pool_gt("D", "Dpump", 6000, 2000, 10, 40, 20, ahora - 300)  # −33 %: stop
    r.ciclo(ahora + 90, SOL)
    del gt.pools["E"]  # sin datos: vence por tiempo al último precio
    r.ciclo(ahora + 21 * 60, SOL)
    motivos = dict(db.execute("SELECT symbol || mint, motivo FROM rapida_pos").fetchall())
    assert motivos["TSTDpump"] == "stop" and motivos["TSTEpump"] == "tiempo"
    assert r.caja() < 10.0


def test_sale_si_se_apaga_la_actividad():
    db = sqlite3.connect(":memory:")
    gt = FakeGT()
    r = Rapida(db, gt, ReglasRapida(activa=True), costo=costo_ida_vuelta)
    ahora = int(time.time())
    gt.pools["F"] = pool_gt("F", "Fpump", 9000, 2000, 30, 10, 20, ahora - 300)
    r.ver_nuevos(list(gt.pools.values()), ahora)
    r.ciclo(ahora, SOL)
    gt.pools["F"] = pool_gt("F", "Fpump", 9600, 90, 2, 1, 2, ahora - 300)  # casi nadie opera
    r.ciclo(ahora + 120, SOL)  # aún no pasan 5 min
    assert db.execute("SELECT estado FROM rapida_pos").fetchone()[0] == "abierta"
    r.ciclo(ahora + 6 * 60, SOL)
    assert db.execute("SELECT estado, motivo FROM rapida_pos").fetchone() == ("cerrada", "sin actividad")


def test_pausada_no_compra():
    db = sqlite3.connect(":memory:")
    gt = FakeGT()
    r = Rapida(db, gt, costo=costo_ida_vuelta)  # por defecto pausada (plan A, 2026-12-10)
    ahora = int(time.time())
    gt.pools["A"] = pool_gt("A", "Apump", 9000, 2000, 30, 10, 20, ahora - 300)
    r.ver_nuevos(list(gt.pools.values()), ahora)
    r.ciclo(ahora, SOL)
    assert db.execute("SELECT COUNT(*) FROM rapida_pos").fetchone()[0] == 0
