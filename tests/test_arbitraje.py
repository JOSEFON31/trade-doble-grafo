import io
import json
import math
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from doblegrafo.arbitraje import (Config, Instantanea, Libro, comprar, construir_grafo, ciclos_cortos,
                                  ciclos_negativos_bellman_ford, escanear, precios_usd, vender)
from doblegrafo.arbitraje_vivo import Papel, correr_papel, main


def L(ex, base, quote, bid, ask, qty=1e6, fee=0.001, ts=0.0):
    return Libro(ex, base, quote, [(bid, qty)], [(ask, qty)], fee, ts)


def mercado_justo(ts=0.0):
    """Precios coherentes: no debería haber arbitraje tras comisiones."""
    libros = []
    for ex in ("a", "b"):
        libros += [L(ex, "BTC", "USDT", 59990, 60010, 10, ts=ts), L(ex, "ETH", "USDT", 2999, 3001, 100, ts=ts),
                   L(ex, "ETH", "BTC", 0.04999, 0.05001, 100, ts=ts)]
    return Instantanea(ts, libros)



class ArbitrajeTest(unittest.TestCase):
    def test_recorrer_libro_y_comision(self):
        l = Libro("x", "BTC", "USDT", [(100, 1), (90, 1)], [(110, 1), (120, 1)], 0.0)
        assert vender(l, 1.5) == 100 + 45
        assert vender(l, 3) is None
        assert math.isclose(comprar(l, 110 + 60), 1.5)
        assert comprar(l, 1000) is None
        l.comision = 0.01
        assert math.isclose(vender(l, 1), 99)


    def test_precios_usd(self):
        p = precios_usd(mercado_justo().libros)
        assert math.isclose(p["BTC"], 60000)
        assert math.isclose(p["ETH"], 3000)


    def test_mercado_justo_sin_arbitraje(self):
        res = escanear(mercado_justo(), Config())
        assert res["rentables_tras_costos"] == 0
        assert res["ciclos_bellman_ford"] == 0


    def test_triangular_detectado_y_limitado_por_profundidad(self):
        inst = mercado_justo()
        # ETH/BTC mal valuado en el exchange a: comprar ETH con BTC barato (1 %).
        inst.libros = [l for l in inst.libros if not (l.exchange == "a" and l.base == "ETH" and l.quote == "BTC")]
        inst.libros.append(Libro("a", "ETH", "BTC", [(0.04940, 100)], [(0.04950, 0.2)], 0.001))
        res = escanear(inst, Config(transferencias=False))
        assert res["ciclos_bellman_ford"] >= 1
        op = res["oportunidades"][0]
        assert op["mejor_usd"] > 0 and not op["usa_transferencia"]
        assert op["mejor_tamano_usd"] <= 1000  # solo hay 0.2 ETH (~600 USD) del lado barato
        assert op["inicio"][1] == "USDT"


    def test_entre_exchanges_transferencia_vs_inventario(self):
        inst = mercado_justo()
        # BTC 0.6 % más caro en el exchange b (tipo "prima").
        inst.libros = [l for l in inst.libros if not (l.exchange == "b" and l.base == "BTC")]
        inst.libros.append(L("b", "BTC", "USDT", 60350, 60370, 10))
        # Con transferencias reales (comisión fija 0.0002 BTC y 40 min de riesgo) no alcanza con 100 USD.
        con_transfer = escanear(inst, Config(monto_usd=100))
        inv = escanear(inst, Config(inventario=True))
        assert inv["rentables_tras_costos"] >= 1
        op = inv["oportunidades"][0]
        assert any("vender en b: BTC->USDT" in p for p in op["pasos"])
        assert op["minutos"] == 0
        assert con_transfer["rentables_tras_costos"] <= inv["rentables_tras_costos"]


    def test_bellman_ford_coincide_con_enumeracion(self):
        inst = mercado_justo()
        inst.libros.append(L("a", "SOL", "USDT", 150, 150.1, 1e4))
        inst.libros.append(L("a", "SOL", "BTC", 0.00254, 0.002545, 1e4))  # SOL barato en BTC
        nodos, aristas, _ = construir_grafo(inst, Config(transferencias=False))
        bf = ciclos_negativos_bellman_ford(nodos, aristas)
        cortos = ciclos_cortos(nodos, aristas, 4)
        assert bf and cortos
        for c in bf:
            assert sum(a.peso for a in c) < 0


    def test_restringidos_marcados_y_excluibles(self):
        inst = mercado_justo()
        inst.libros += [L("upbit", "BTC", "KRW", 90_000_000, 90_050_000, 10),
                        L("upbit", "USDT", "KRW", 1420, 1421, 1e7)]
        res = escanear(inst, Config(inventario=True))
        assert res["rentables_tras_costos"] >= 1  # prima de ~5 %
        assert any("Corea" in r for r in res["oportunidades"][0]["restricciones"])
        res2 = escanear(inst, Config(inventario=True, excluir_restringidos=True))
        assert "upbit" not in res2["exchanges"]


    def test_papel_ejecuta_con_libros_posteriores(self):
        con_prima = mercado_justo(ts=0)
        con_prima.libros = [l for l in con_prima.libros if not (l.exchange == "b" and l.base == "BTC")]
        con_prima.libros.append(L("b", "BTC", "USDT", 60350, 60370, 10))
        # La prima desaparece en la instantánea siguiente: la ejecución debe dar ~0 o pérdida.
        despues = mercado_justo(ts=2)
        cfg = Config(inventario=True)
        papel = Papel(cfg, capital_usd=1000, latencia_seg=1)
        res = correr_papel([con_prima, despues], cfg, papel)
        assert res["con_oportunidad"] == 1 and res["ejecutadas"] == 1
        assert res["esperado_usd"] > 0 and res["realizado_usd"] < 0

        # Si la prima persiste, la ejecución en papel gana.
        persiste = Instantanea(2, list(con_prima.libros))
        papel2 = Papel(cfg, capital_usd=1000, latencia_seg=1)
        res2 = correr_papel([con_prima, persiste], cfg, papel2)
        assert res2["realizado_usd"] > 0


    def test_papel_con_transferencia_espera_el_transito(self):
        base = mercado_justo(ts=0)
        base.libros = [l for l in base.libros if l.exchange == "a" or l.base == "USDT"]  # en b solo BTC/USDT
        base.libros.append(L("b", "BTC", "USDT", 63000, 63010, 10))  # 5 % de prima: alcanza con transferencia
        cfg = Config(monto_usd=1000)
        papel = Papel(cfg, capital_usd=1000, latencia_seg=1)
        insts = [base, Instantanea(2, list(base.libros)), Instantanea(600, list(base.libros)),
                 Instantanea(3000, list(base.libros)), Instantanea(4000, list(base.libros))]
        res = correr_papel(insts, cfg, papel)
        assert res["ejecutadas"] == 1
        assert res["realizado_usd"] > 0


    def test_cli_repetir(self):
        tmp_path = Path(tempfile.mkdtemp())
        f = tmp_path / "i.jsonl"
        f.write_text("\n".join(json.dumps(i.a_dict()) for i in [mercado_justo(0), mercado_justo(15)]))
        buf = io.StringIO()
        with redirect_stdout(buf):
            main(["repetir", str(f), "--historial", str(tmp_path / "h.csv")])
        out = json.loads(buf.getvalue())
        assert out["instantaneas"] == 2 and out["ejecutadas"] == 0
        escaneos = (tmp_path / "h_escaneos.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(escaneos), 3)  # cabecera + una fila por instantánea

    def test_mas_cercanos_no_son_idas_y_vueltas(self):
        res = escanear(mercado_justo(), Config(inventario=True))
        cerca = res["mas_cercanas_sin_ganancia"]
        self.assertTrue(cerca)
        for o in cerca:
            self.assertGreaterEqual(len(o["pasos"]), 3)
            self.assertLess(o["bruto_bps"], 0)
