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
        db.execute("INSERT INTO pf_coins (mint, symbol, name, created_ts, mc, max_mc, complete) VALUES (?,?,?,?,?,?,?)",
                   (m, s, n, ct, mc, mc, comp))
    db.executemany("INSERT INTO pf_fotos VALUES (?,?,?,?)", [("O1pump", t - 3600, 55_000, 1),
                                                             ("Rpump", t - 3600, 50_000, 1)])
    assert r.narr.ciclo(t, 60.0) == 1
    est = r.narr.estado_json()
    assert [a["symbol"] for a in est["abiertas"]] == ["LAURA"] and est["evaluadas"]["cayó (¿rug?)"] == 1
    # duplica: vende 75 %
    r.narr.actualizar({"mint": "O1pump", "mc": 130_000, "complete": True}, t + 600, 60.0)
    assert r.narr.estado_json()["abiertas"][0]["etapa"] == "loteria"


def test_salto_imposible():
    from doblegrafo.memes_radar import salto_imposible
    assert salto_imposible(1_000, 1e9) and not salto_imposible(1_000, 90_000) and not salto_imposible(None, 1e9)
