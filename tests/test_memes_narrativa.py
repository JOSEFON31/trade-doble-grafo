import sqlite3

from doblegrafo.memes_narrativa import analizar, clave, grupos


def test_clave_y_grupos():
    assert clave("The Real $PEPE coin 🐸") == "pepe" == clave("pepe")
    ms = [{"mint": f"M{i}pump", "symbol": s, "name": n, "created_ts": 100 + i, "max_mc": 0}
          for i, (s, n) in enumerate([("PEPE", "Pepe"), ("PEPE2", "Pepe Coin"), ("pepe", "Frog"), ("DOG", "Doggo")])]
    gs = sorted(grupos(ms), key=len)
    assert [len(g) for g in gs] == [1, 3] and gs[1][0]["mint"] == "M0pump"


def test_analizar_mide_si_gana_la_primera():
    db = sqlite3.connect(":memory:")
    db.executescript("CREATE TABLE pf_coins (mint TEXT, symbol TEXT, name TEXT, created_ts INT, max_mc REAL, complete INT);"
                     "CREATE TABLE pf_fotos (mint TEXT, ts INT, mc REAL, complete INT);")
    filas = [("A1pump", "CAT", "Cat", 1000, 5e6, 1), ("A2pump", "CAT", "cat", 1100, 2e4, 0),
             ("A3pump", "CATS", "Cat", 1200, 1e4, 0), ("Bpump", "SOLO", "solo", 1000, 3e4, 0)]
    db.executemany("INSERT INTO pf_coins VALUES (?,?,?,?,?,?)", filas)
    db.executemany("INSERT INTO pf_fotos VALUES (?,?,?,?)", [("A1pump", 1150, 1e5, 0), ("A1pump", 1300, 5e6, 1)])
    r = analizar(db)
    assert r["grupos_3_o_mas"] == 1 and r["gana_la_primera_lanzada"] == 1.0 and r["gana_la_primera_graduada"] == 1.0
    assert r["senal_original_al_3a_copia"]["n"] == 1 and r["senal_original_al_3a_copia"]["mediana_max_mult"] == 50.0


def test_cartera_narrativa_compra_la_primera_graduada_con_copias(tmp_path):
    from test_memes_radar import FakeBot, FakePF
    from doblegrafo.memes_radar import Radar
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000
    db = r.db
    filas = [("O1pump", "LAURA", "Laura", t - 7200, 60_000, 1), ("O2pump", "LAURA", "laura coin", t - 3600, 20_000, 0),
             ("O3pump", "laura", "Laura", t - 1800, 9_000, 0), ("Rpump", "RUG", "rug", t - 7200, 300, 1),
             ("R2pump", "RUG", "rug", t - 3000, 9000, 0), ("R3pump", "RUG", "rug", t - 2000, 9000, 0)]
    for m, s, n, ct, mc, comp in filas:
        db.execute("INSERT INTO pf_coins (mint, symbol, name, created_ts, mc, max_mc, complete, mc_ts) "
                   "VALUES (?,?,?,?,?,?,?,?)", (m, s, n, ct, mc, mc, comp, t - 60))
    db.executemany("INSERT INTO pf_fotos VALUES (?,?,?,?)", [("O1pump", t - 3600, 55_000, 1),
                                                             ("Rpump", t - 3600, 50_000, 1)])
    assert r.narr.ciclo(t, 60.0) == 1
    est = r.narr.estado_json()
    assert [a["symbol"] for a in est["abiertas"]] == ["LAURA"] and est["evaluadas"]["cayó (¿rug?)"] == 1
    assert db.execute("SELECT sol FROM narr_pos").fetchone()[0] == 1.0  # 1 SOL por compra
    # +40 %: todavía no vende
    r.narr.actualizar({"mint": "O1pump", "mc": 84_000, "complete": True}, t + 300, 60.0)
    assert r.narr.estado_json()["abiertas"][0]["etapa"] == "inicial"
    # +50 %: vende 80 % (recupera lo invertido + ~20 %) y deja 20 % de lotería
    r.narr.actualizar({"mint": "O1pump", "mc": 93_000, "complete": True}, t + 600, 60.0)
    a = r.narr.estado_json()["abiertas"][0]
    assert a["etapa"] == "loteria" and 1.1 < a["cobrado"] <= 1.25
    assert abs(db.execute("SELECT resto FROM narr_pos").fetchone()[0] - 0.2) < 1e-9


def test_salto_imposible():
    from doblegrafo.memes_radar import salto_imposible
    assert salto_imposible(1_000, 1e9) and not salto_imposible(1_000, 90_000) and not salto_imposible(None, 1e9)


def test_narrativa_no_compra_con_precio_viejo(tmp_path):
    from test_memes_radar import FakeBot, FakePF
    from doblegrafo.memes_radar import Radar
    r = Radar(tmp_path, FakePF(), FakeBot())
    t = 1_800_000_000
    for i, m in enumerate(("T1pump", "T2pump", "T3pump")):
        r.db.execute("INSERT INTO pf_coins (mint, symbol, name, created_ts, mc, max_mc, complete, mc_ts) "
                     "VALUES (?,?,?,?,?,?,?,?)", (m, "TESLA", "Tesla", t - 7200 + i, 27_000, 27_000, int(i == 0),
                                                  t - 4 * 3600))  # el precio es el de hace 4 h
    r.db.execute("INSERT INTO pf_fotos VALUES ('T1pump', ?, 26700, 1)", (t - 4 * 3600,))
    assert r.narr.por_refrescar(t) == ["T1pump"]
    assert r.narr.ciclo(t, 60.0) == 0 and r.narr.estado_json()["abiertas"] == []
    r.db.execute("UPDATE pf_coins SET mc=1100, mc_ts=? WHERE mint='T1pump'", (t - 30,))  # el precio de verdad
    assert r.narr.ciclo(t, 60.0) == 0 and r.narr.estado_json()["evaluadas"] == {"cayó (¿rug?)": 1}


def test_narrativa_anula_lo_de_la_version_con_bug():
    import sqlite3 as sq
    from doblegrafo.memes_narrativa import ESQUEMA, Narrativa
    db = sq.connect(":memory:")
    db.executescript(ESQUEMA)
    db.execute("INSERT INTO narr_pos (mint, symbol, ts, sol, entrada, grupo, pico, estado, cobrado, motivo) "
               "VALUES ('Tpump', 'TESLA', 1, 0.5, 27000, 3, 27000, 'cerrada', 0.02, 'stop')")
    db.execute("INSERT INTO narr_estado VALUES ('caja', 8.56)")
    n = Narrativa(db)
    assert n.caja() == 10
    assert db.execute("SELECT estado FROM narr_pos").fetchone()[0] == "anulada"


def test_narrativa_ignora_una_lectura_rota_y_reabre_la_loteria(tmp_path):
    from test_memes_radar import FakeBot, FakePF
    from doblegrafo.memes_radar import Radar
    r = Radar(tmp_path, FakePF(), FakeBot())
    db, n, t = r.db, r.narr, 1_800_000_000
    db.execute("INSERT INTO pf_coins (mint, symbol, mc) VALUES ('Bpump', 'BEAT', 1_400_000)")
    db.execute("INSERT INTO narr_pos (mint, symbol, ts, sol, entrada, grupo, pico, resto, cobrado, etapa) "
               "VALUES ('Bpump', 'BEAT', ?, 1.0, 230_000, 3, 230_000, 0.2, 1.48, 'loteria')", (t,))
    n.actualizar({"mint": "Bpump", "mc": 1_400_000}, t + 60, 60.0)
    n.actualizar({"mint": "Bpump", "mc": 39.5}, t + 120, 60.0)  # lectura rota aislada
    assert n.abiertas() == ["Bpump"]
    n.actualizar({"mint": "Bpump", "mc": 1_450_000}, t + 180, 60.0)
    assert n.abiertas() == ["Bpump"]
    n.actualizar({"mint": "Bpump", "mc": 30}, t + 240, 60.0)
    n.actualizar({"mint": "Bpump", "mc": 25}, t + 300, 60.0)  # confirmada: ahora sí muere
    assert n.abiertas() == []
    # la versión anterior la cerró en 0: al arrancar se reabre si la moneda sigue viva
    db.execute("DELETE FROM narr_estado WHERE k='v3'")
    from doblegrafo.memes_narrativa import Narrativa
    n2 = Narrativa(db)
    assert n2.abiertas() == ["Bpump"]
    assert abs(db.execute("SELECT resto FROM narr_pos").fetchone()[0] - 0.2) < 1e-9
