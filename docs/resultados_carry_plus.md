# Carry de funding con palancas: resultados (2026-12-02)

Datos: 20 candidatos (BTC, ETH, SOL, XRP, DOGE, BNB, ADA, LINK, AVAX, LTC × Binance/Bybit), velas de 8 h y funding desde 2020 hasta 2026-12-01. Dentro de muestra: 2020-06 a 2023. Fuera de muestra: 2024-01-01 a 2026-12-01. 100 USD, compuesto.
Tasas fijas (DefiLlama ahora cobra por el historial, HTTP 402): préstamo USDC 4 %, toma de USDC 8 % + 1 %, stETH 3 %.
Nodo de régimen: BTC x1, exportado de `nodo_metricas.py` (reproduce 100 → 136 desde 2024); termina el 2026-10-30.

## Fuera de muestra 2024–2026

|Configuración|CAGR|Caída máx.|Sharpe|Liq.|
|---|---|---|---|---|
|BTC x1 siempre dentro|+6,7 %|0,5 %|11,5|0|
|BTC x2|+4,6 %|3,4 %|3,9|0|
|BTC x3|+1,9 %|11,6 %|1,1|0|
|BTC x5|cuenta a cero en 2021|100 %|–|1|
|ETH en stETH x1 + USDC prestado|**+9,9 %**|0,2 %|15,2|0|
|Rotación 8 h x1 (walk-forward)|+6,2 %|1,2 %|5,6|0|
|Rotación x1 repartida en 3|+3,2 %|0,6 %|4,6|0|
|Rotación + colateral x1 / x2 / x3|+7,2 % / +8,4 % / **+9,4 %**|0,4 / 0,8 / 1,8 %|8,7 / 5,0 / 3,3|0|
|Rotación + colateral x5|−5,2 %|30,9 %|−0,2|2|
|Nodo dentro / efectivo fuera|+12,6 %|34,1 %|0,55|0|
|Nodo dentro / BTC carry fuera|+10,8 %|34,1 %|0,50|0|
|Nodo dentro / ETH stETH carry fuera|+10,9 %|34,1 %|0,50|0|

Por año, rotación + colateral x3: 2024 +20,5 %, 2025 +4,1 %, 2026 +3,7 %. ETH stETH x1: 2024 +17,1 %, 2025 +7,6 %, 2026 +4,4 %.

## Conclusiones

- El apalancamiento no crea crecimiento exponencial: el préstamo de USDC se come el funding extra, y en x5 una subida brusca liquida. Dentro de muestra x3 da +98 %/año y x5 +128 %, casi todo de 2021 y con parámetros elegidos con esos datos.
- Lo robusto en el rango 8–15 %: ETH en stETH x1 (≈10 %, caída 0,2 %) o rotación + colateral x2–x3 (8–9 %). Desde 2025 el funding está bajo y todo rinde 3–8 %.
- Combinar con el nodo no suma: entrar y salir del carry en cada cambio del nodo cuesta más de lo que rinde (≈67 USD de costes frente a 28 de funding). En la fila de walk-forward el carry nunca llega a abrir.
- Pendiente: el walk-forward arranca al cierre del 2024-01-01 y las filas fijas al cierre del 2023-12-31 (difieren en un día, +3,6 % del nodo). Tasas reales de préstamo y staking.
