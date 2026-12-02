import unittest

from doblegrafo.arbitraje_historico import a_usd, prima, simular

T0 = 1_700_000_000_000


def serie(precios, vol=10.0):
    return {T0 + i * 60_000: (p, vol) for i, p in enumerate(precios)}


class HistoricoTest(unittest.TestCase):
    def test_sin_diferencial_no_gana(self):
        usd = {"a": serie([100] * 10), "b": serie([100.05] * 10)}
        r = simular(usd, comision=0.001, rebalanceo=0.0005, pct_volumen=0.01, capital=1000)
        self.assertEqual(r["operaciones"], 0)
        self.assertAlmostEqual(r["ganancia_usd"], 0, places=6)

    def test_diferencial_grande_gana_limitado_por_volumen(self):
        usd = {"a": serie([100] * 10, vol=100), "b": serie([102] * 10, vol=100)}
        r = simular(usd, comision=0.001, rebalanceo=0.0005, pct_volumen=0.01, capital=1000)
        self.assertEqual(r["operaciones"], 10)  # una por minuto, no una por par
        # 100 USD por operación (1 % del volumen), 2 % de diferencia menos 0,2 % de comisiones
        self.assertGreater(r["ganancia_usd"], 10 * 100 * 0.015)
        self.assertLess(r["ganancia_usd"], 10 * 100 * 0.02)
        self.assertIn("a->b", r["por_par"])

    def test_el_saldo_se_agota_sin_rebalanceo(self):
        # 1.000 USD en total: 250 USD en efectivo en "a"; con 100 USD por operación caben 2.
        usd = {"a": serie([100] * 30, vol=1000), "b": serie([103] * 30, vol=1000)}
        r = simular(usd, 0.001, 0.0005, 0.001, 1000, capital_total=1000, lote_horas=100)
        self.assertLessEqual(r["operaciones"], 3)
        self.assertGreater(r["minutos_sin_saldo"], 20)

    def test_krw_y_prima(self):
        series = {"a": serie([100] * 3), "k": serie([110_000] * 3)}
        usd = a_usd(series, {"a": "USDT", "k": "KRW"}, {}, krw_fijo=1000)
        self.assertAlmostEqual(usd["k"][T0][0], 110)
        p = prima(usd, "k", ["a"])
        self.assertAlmostEqual(p["media_pct"], 10.0)


if __name__ == "__main__":
    unittest.main()
