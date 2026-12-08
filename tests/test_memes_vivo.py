import json
import time
import urllib.request

from doblegrafo.memes_vivo import Bot, Config, servir

POOL = "PoolAAA"
MINT = "MintAAA"


class FakeHttp:
    """Simula GeckoTerminal: un token que sube 40 % en las últimas 6 h con volumen x5."""
    calls = 0

    def __init__(self):
        self.precio = 1.0

    def get_json(self, url, params=None, data=None):
        ahora_h = int(time.time()) // 3600 * 3600
        if "token_price" in url:
            return {"data": {"attributes": {"token_prices": {"So11111111111111111111111111111111111111112": "80"}}}}
        if "/ohlcv/" in url:
            filas = []
            for k in range(100, 0, -1):
                ts = ahora_h - k * 3600
                p = 1.0 if k > 6 else 1.0 + 0.4 * (7 - k) / 6
                filas.append([ts, p, p * 1.01, p * 0.99, p, 50_000 if k <= 6 else 10_000])
            return {"data": {"attributes": {"ohlcv_list": list(reversed(filas))}}}
        if "/tokens/" in url and url.endswith("/info"):
            return {"data": {"attributes": {"name": "Dog Wif Test", "symbol": "DWT", "mint_authority": "no",
                                            "freeze_authority": "no", "holders": {"distribution_percentage": {"top_10": "20"}}}}}
        if "/pools/multi/" in url:
            return {"data": [{"attributes": {"address": POOL, "base_token_price_usd": str(self.precio),
                                             "reserve_in_usd": "2000000"}}]}
        if "pools" in url:
            if (params or {}).get("page", 1) > 1:
                return {"data": []}
            return {"data": [{"id": "solana_" + POOL, "attributes": {"address": POOL, "name": "DWT / SOL",
                     "reserve_in_usd": "2000000", "volume_usd": {"h24": "900000"}, "base_token_price_usd": "1.4"},
                     "relationships": {"base_token": {"data": {"id": "solana_" + MINT}},
                                       "quote_token": {"data": {"id": "solana_So111"}},
                                       "dex": {"data": {"id": "raydium"}}}}]}
        return None


def test_bot_papel_compra_vende_y_visor(tmp_path):
    http = FakeHttp()
    bot = Bot(tmp_path, Config(capital_sol=1.0, recolector=False, comprar_momentum=True), http)
    assert bot.modo == "papel"
    bot.iniciar_capital()
    assert abs(bot.get("capital_ini_sol") - 1.0) < 1e-9
    bot.refrescar_y_buscar()
    ab = bot.abiertas()
    assert len(ab) == 1 and ab[0][3] == "DWT"
    # sube x5 → toma de ganancia (+300 %)
    http.precio = 6.0
    bot.revisar_salidas()
    assert not bot.abiertas()
    est = bot.estado_json()
    assert est["cerradas"][0]["motivo"] == "toma de ganancia"
    assert est["equity_sol"] > 1.3  # 10 % por operación que sube x6
    srv = servir(bot, 0)
    puerto = srv.server_address[1]
    html = urllib.request.urlopen(f"http://127.0.0.1:{puerto}/").read().decode()
    assert "Bot de memecoins" in html
    j = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{puerto}/api/estado").read())
    assert j["modo"] == "papel"
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{puerto}/api/pausar", method="POST"))
    assert bot.get("pausado") is True
    srv.shutdown()


def test_real_apagado_sin_frase(tmp_path):
    (tmp_path / "real.json").write_text(json.dumps({"activar": True, "confirmacion": "si", "keypair": "x"}))
    bot = Bot(tmp_path, Config(recolector=False), FakeHttp())
    assert bot.modo == "papel" and bot.real is None
