import random
import unittest
from datetime import datetime, timezone

from doblegrafo.carry_plus import (PERIOD, Config, Rates, Venue, simulate, stats, walk_forward, _ts)

T0 = _ts("2022-01-01")


def venue(ex, coin, rate, n=3 * 400, seed=1, pump_at=None, pump=0.0, drift=0.0):
    rng = random.Random(seed)
    bars, px = {}, 100.0
    for i in range(n):
        t = T0 + i * PERIOD
        o = px
        px = px * (1 + drift + rng.gauss(0, 0.01))
        hi = max(o, px) * (1 + pump if pump_at == i else 1.002)
        bars[t] = (o, hi, min(o, px) * 0.998, px, o, hi, min(o, px) * 0.998, px)
    times = [T0 + (i + 1) * PERIOD for i in range(n)]
    rates = [rate(i) if callable(rate) else rate for i in range(n)]
    return Venue(ex, coin, bars, times, rates)


def day(i):
    return datetime.fromtimestamp(T0 + i * PERIOD, timezone.utc).date().isoformat()


ZERO = Rates(lend_default=0.0, borrow_default=0.0, stake_default=0.0, borrow_spread=0.0)


class CarryPlusTest(unittest.TestCase):
    def test_x1_gana_el_funding_menos_costes(self):
        v = venue("binance", "BTC", 0.0001)  # 0,01 % cada 8 h = 10,95 %/año
        r = simulate([v], Config(rotate=False, fixed="binance:BTC", always_in=True), day(0), day(3 * 365 - 1),
                     rates=ZERO)
        s = stats(r.curve)
        self.assertEqual(r.liquidations, 0)
        self.assertAlmostEqual(s["cagr"], 0.1157, delta=0.01)  # compuesto de 10,95 % menos la entrada
        self.assertLess(s["caida_maxima"], 0.01)

    def test_apalancamiento_paga_prestamo(self):
        v = venue("binance", "BTC", 0.0001)
        rates = Rates(lend_default=0.0, borrow_default=0.10, borrow_spread=0.0)
        c = Config(rotate=False, fixed="binance:BTC", always_in=True)
        x1 = stats(simulate([v], c, day(0), day(1000), rates=rates).curve)["cagr"]
        x3 = stats(simulate([v], Config(**{**c.__dict__, "leverage": 3}), day(0), day(1000), rates=rates).curve)["cagr"]
        # 3·10,95 % − 2·10 % ≈ 12,9 %: el préstamo se come casi todo lo extra
        self.assertLess(x3 - x1, 0.03)

    def test_subida_brusca_liquida_x5_en_altcoin_pero_no_x1(self):
        v = venue("binance", "DOGE", 0.0001, pump_at=300, pump=0.5)
        v.haircut, v.mmr = 0.15, 0.01
        base = dict(rotate=False, fixed="binance:DOGE", always_in=True)
        self.assertEqual(simulate([v], Config(**base), day(0), day(399), rates=ZERO).liquidations, 0)
        self.assertGreaterEqual(simulate([v], Config(**base, leverage=5), day(0), day(399),
                                         rates=ZERO).liquidations, 1)

    def test_rotacion_va_al_mayor_funding_sin_mirar_el_futuro(self):
        a = venue("binance", "BTC", lambda i: 0.0001 if i < 600 else 0.0, seed=2)
        b = venue("bybit", "ETH", lambda i: 0.00002 if i < 600 else 0.0003, seed=3)
        # periodos: 600 = día 200
        r = simulate([a, b], Config(rotate=True, window_days=3, hurdle_days=30), day(0), day(1199), rates=ZERO)
        # al principio debe estar en BTC (mayor funding) y luego pasar a ETH en bybit
        self.assertGreater(r.trades, 1)
        early = simulate([a, b], Config(rotate=True, window_days=3, hurdle_days=30), day(0), day(450), rates=ZERO)
        # cambiar el futuro (después del día 200) no altera la primera parte
        b2 = venue("bybit", "ETH", lambda i: 0.00002 if i < 600 else -0.01, seed=3)
        early2 = simulate([a, b2], Config(rotate=True, window_days=3, hurdle_days=30), day(0), day(450), rates=ZERO)
        self.assertEqual(early.curve, early2.curve)
        self.assertIs(simulate([a, b], Config(rotate=True, window_days=3, hurdle_days=30), day(0), day(1199),
                               rates=ZERO).curve[-1][1] > early.curve[-1][1], True)

    def test_nodo_dentro_usa_su_retorno(self):
        v = venue("binance", "BTC", 0.0001)
        node = {day(i * 3): (1, 0.01) for i in range(10, 20)}
        r = simulate([v], Config(rotate=False, fixed="binance:BTC", always_in=True), day(0), day(3 * 40),
                     rates=ZERO, node=node)
        self.assertEqual(r.node_days, 10)
        # con colateral que rinde, los días en el nodo no cobran además el préstamo de USDC
        cash = simulate([v], Config(rotate=False, fixed="ninguno", yield_cash=True), day(0), day(3 * 40),
                        rates=Rates(lend_default=0.5), node=node)
        self.assertAlmostEqual(cash.curve[-1][1], 100 * (1 + 0.5 / 1095) ** (3 * 30) * 1.01 ** 10, delta=0.5)
        self.assertGreater(r.curve[-1][1], 100 * 1.01 ** 10 * 0.99)

    def test_walk_forward_corre(self):
        a = venue("binance", "BTC", 0.0001, n=3 * 800)
        b = venue("bybit", "ETH", 0.00015, n=3 * 800, seed=5)
        run, wins = walk_forward([a, b], Config(), start=day(0), end=day(3 * 790), oos_from=day(3 * 400),
                                 rates=ZERO)
        self.assertTrue(wins)
        self.assertGreater(run.curve[-1][1], 100)


if __name__ == "__main__":
    unittest.main()
