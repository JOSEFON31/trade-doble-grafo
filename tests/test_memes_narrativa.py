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
