import sqlite3

from doblegrafo.memes_relampago import Relampago, ReglasRelampago, comprar, vender


def nuevo(mint="Mpump", dev="DEV", vs=30.0, vt=1_073_000_000.0):
    return {"txType": "create", "mint": mint, "symbol": "TST", "traderPublicKey": dev,
            "vSolInBondingCurve": vs, "vTokensInBondingCurve": vt}


class Curva:
    """Simula la curva de pump.fun para generar operaciones coherentes."""

    def __init__(self, vs=30.0, vt=1_073_000_000.0):
        self.vs, self.vt = vs, vt

    def op(self, quien, sol, compra=True, mint="Mpump"):
        k = self.vs * self.vt
        if compra:
            self.vs += sol
        else:
            self.vs -= sol
        self.vt = k / self.vs
        return {"txType": "buy" if compra else "sell", "mint": mint, "traderPublicKey": quien, "solAmount": sol,
                "vSolInBondingCurve": self.vs, "vTokensInBondingCurve": self.vt}


class FakeCurvas:
    def __init__(self, sol_real):
        self.sol_real = sol_real

    def leer(self, mints, sol):
        return {m: {"sol_real": self.sol_real, "completa": False} for m in mints}


def test_curva_ida_y_vuelta_pierde_comisiones():
    tok = comprar(30, 1.073e9, 0.5, 0.01)
    back = vender(30 + 0.495, 1.073e9 - tok, tok, 0.01)
    assert 0.485 < back < 0.495  # ~2 % menos: 1 % de comisión por lado


def preparar(sol_real=10.0, **kw):
    db = sqlite3.connect(":memory:")
    r = Relampago(db, ReglasRelampago(**kw), curvas=FakeCurvas(sol_real))
    t = 1000.0
    assert r.token_nuevo(nuevo(), t) == "Mpump"
    return r, db, t


def rafaga(r, c, t, n=10, sol=0.4):
    for i in range(n):
        r.trade(c.op(f"W{i}", sol), t + i)
    return t + n


def test_entra_con_retraso_y_toma_ganancia():
    r, db, t = preparar()
    c = Curva()
    r.trade(c.op("DEV", 2.0), t)  # la compra del creador no cuenta
    for i in range(8):  # todas en el mismo segundo: la señal sale con la 8.ª compra
        r.trade(c.op(f"W{i}", 0.4), t + 1)
    r.trade(c.op("W8", 0.4), t + 2)  # 1 s después: todavía no se llena (retraso 1,5 s)
    assert db.execute("SELECT COUNT(*) FROM rel_pos").fetchone()[0] == 0
    t += 1
    r.trade(c.op("X", 0.3), t + 2)  # primera operación después de 1,5 s: se llena aquí
    (precio_in,) = db.execute("SELECT precio_in FROM rel_pos").fetchone()
    assert precio_in > 30 / 1.073e9  # pagó más caro que al principio: llegó tarde
    assert abs(r.caja() - (10 - 0.5 - 0.0005)) < 1e-9
    t = rafaga(r, c, t + 3, n=12, sol=1.5)  # sube fuerte
    r.trade(c.op("Y", 0.1), t + 3)
    est, motivo, cob = db.execute("SELECT estado, motivo, cobrado FROM rel_pos").fetchone()
    assert est == "cerrada" and motivo.startswith("ganancia") and cob > 0.6
    js = r.estado_json()
    assert js["cerradas"] == 1 and js["ganadoras"] == 1 and js["total"] > 10


def test_no_entra_sin_sol_real_ni_con_pocas_wallets():
    r, db, t = preparar(sol_real=0.0)
    c = Curva()
    t = rafaga(r, c, t)
    r.trade(c.op("X", 0.3), t + 3)
    assert db.execute("SELECT COUNT(*) FROM rel_pos").fetchone()[0] == 0
    assert r.rechazos.get("poco SOL real") == 1
    r2, db2, t2 = preparar()
    c2 = Curva()
    for i in range(12):
        r2.trade(c2.op(f"W{i % 3}", 0.5), t2 + i)  # 3 wallets comprando una y otra vez
    r2.trade(c2.op("X", 0.1), t2 + 20)
    assert db2.execute("SELECT COUNT(*) FROM rel_pos").fetchone()[0] == 0


def test_stop_quietud_y_desuscribe():
    r, db, t = preparar()
    c = Curva()
    t = rafaga(r, c, t)
    r.trade(c.op("X", 0.3), t + 2)
    for i in range(6):  # venden fuerte: stop
        r.trade(c.op(f"V{i}", 1.2, compra=False), t + 3 + i)
    r.trade(c.op("Z", 0.05), t + 12)
    assert db.execute("SELECT motivo FROM rel_pos").fetchone()[0] == "stop"
    # segunda moneda: entra y luego nadie opera
    r.token_nuevo(nuevo("Npump"), t)
    c2 = Curva()
    for i in range(10):
        r.trade(c2.op(f"W{i}", 0.4, mint="Npump"), t + 20 + i)
    r.trade(c2.op("X", 0.1, mint="Npump"), t + 32)
    r.tick(t + 33)
    assert db.execute("SELECT COUNT(*) FROM rel_pos WHERE estado='abierta'").fetchone()[0] == 1
    r.tick(t + 32 + 21)  # 20 s sin operaciones: vende
    r.tick(t + 32 + 21 + 7)  # sin operación nueva: se llena al último precio
    assert db.execute("SELECT motivo FROM rel_pos WHERE mint='Npump'").fetchone()[0] == "sin operaciones"
    fuera = r.tick(t + 2000)
    assert set(fuera) == {"Mpump", "Npump"}


def test_reinicio_retoma_abiertas():
    r, db, t = preparar()
    c = Curva()
    t = rafaga(r, c, t)
    r.trade(c.op("X", 0.3), t + 2)
    r.trade(c.op("Y", 0.1), t + 3)
    r2 = Relampago(db, ReglasRelampago())
    assert "Mpump" in r2.monedas and r2.monedas["Mpump"].vs


def test_descarta_mayhem_y_lee_trade_event():
    import base64
    import struct

    from doblegrafo.memes_relampago import TRADE_EVENT, leer_trades
    from doblegrafo.pump_curva import b58decode, b58encode
    db = sqlite3.connect(":memory:")
    r = Relampago(db, ReglasRelampago())
    assert r.token_nuevo({**nuevo("Xpump"), "is_mayhem_mode": True}, 0) is None and r.rechazos == {"mayhem": 1}
    mint = bytes(range(32))
    user = bytes(range(32, 64))
    ev = (TRADE_EVENT + mint + struct.pack("<QQ", 1_500_000_000, 42_000_000_000) + b"\x01" + user
          + struct.pack("<qQQ", 1_800_000_000, 31_500_000_000, 1_022_000_000_000_000) + b"\0" * 40)
    trs = leer_trades(["Program log: Instruction: Buy", "Program data: " + base64.b64encode(ev).decode()])
    assert trs == [{"txType": "buy", "mint": b58encode(mint), "traderPublicKey": b58encode(user), "solAmount": 1.5,
                    "tokenAmount": 42_000.0, "ts": 1_800_000_000, "vSolInBondingCurve": 31.5,
                    "vTokensInBondingCurve": 1_022_000_000.0}]
    assert b58decode(trs[0]["mint"]) == mint


def test_presupuesto_de_helius_corta_nuevas():
    db = sqlite3.connect(":memory:")
    r = Relampago(db, ReglasRelampago(creditos_dia=100))
    assert r.token_nuevo(nuevo("Apump"), 0) == "Apump"
    r.sumar_bytes(5_000_000)  # 5 MB = 100 créditos
    assert r.agotado() and r.token_nuevo(nuevo("Bpump"), 1) is None
    assert r.tick(2) == ["Apump"]  # suelta las vigiladas sin posición
    assert not Relampago(sqlite3.connect(":memory:")).agotado()  # por defecto, sin tope
    r.guardar_consumo()
    assert Relampago(db, ReglasRelampago(creditos_dia=100)).agotado()  # sobrevive a un reinicio


def test_observadores_reciben_el_precio_en_vivo():
    import queue
    db = sqlite3.connect(":memory:")
    r = Relampago(db, ReglasRelampago())
    r.cola = queue.Queue()
    vistos = []
    r.observar("rapida", {"Opump": lambda m, vs, vt, t: vistos.append((m, vs, vt))})
    assert r.cola.get_nowait() == ("sub", "Opump")
    c = Curva()
    r.trade(c.op("W", 1.0, mint="Opump"), 5)
    assert vistos and vistos[0][0] == "Opump" and abs(vistos[0][1] - 31.0) < 1e-9
    r.observar("rapida", {})
    assert r.cola.get_nowait() == ("unsub", "Opump")


def test_sin_escanear_solo_registra_lanzamientos():
    db = sqlite3.connect(":memory:")
    r = Relampago(db, ReglasRelampago(), escanear=False)
    assert r.token_nuevo({**nuevo("Apump"), "name": "Pepe Coin"}, 5) is None
    assert db.execute("SELECT mint, name FROM lanzamientos").fetchall() == [("Apump", "Pepe Coin")]
    assert r.monedas == {}
