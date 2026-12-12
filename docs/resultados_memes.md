# Resultados: memecoins Solana con grafo (2026-12-02)

Datos: GeckoTerminal (velas por hora 2026-04-22 → 2026-12-02), 21.609 posts de Reddit (r/solana, memecoins, solanamemecoins, pumpfun, CryptoMoonShots, SatoshiStreetBets), Wikipedia (14 artículos). GDELT vacío. Corte entrenamiento/prueba: 2026-09-03. Capital 100 USD.

Universo: 120 pools; 56 con historia suficiente; **13 pasan el anti-rug** (29 excluidos por top 10 holders > 50 %, 14 por mint authority activa). Salidas elegidas en entrenamiento: TP +100 %, SL −30 %, 72 h.

| Fee fijo por tx | Dentro de muestra | Fuera de muestra | Azar mismas oportunidades (mediana) | Percentil vs azar | Comprar y mantener |
| --- | --- | --- | --- | --- | --- |
| 0,02 USD | +1.394 % | +86,7 % (caída 64 %) | +110,7 % | 0,43 | +29,2 % |
| 0,10 USD | +1.264 % | +69,2 % (caída 66 %) | +97,7 % | 0,41 | +28,8 % |
| 0,50 USD | +724 % | −18,6 % (caída 79 %) | +4,9 % | 0,41 | +26,4 % |

**Conclusión:** fuera de muestra la estrategia no le gana al azar en los mismos tokens. Las ganancias absolutas vienen del sesgo de supervivencia (tokens vivos hoy), no de la señal. El +1.264 % dentro de muestra es sobreajuste: las aristas con más peso (wiki→solana 0,34 → 0,05; momentum→memes_general 0,29 → −0,02; momentum→gatos 0,41 → −0,13) se desinflan o cambian de signo fuera de muestra. Con 13 tokens tampoco hay muestra suficiente para descartar una señal pequeña. Con Reddit incompleto (antes de arreglar el 422 de arctic-shift) la misma corrida daba +280 % fuera de muestra: el resultado es inestable.

Lo único que se sostuvo con signo positivo fuera de muestra (sin significancia): `caida → memes_general` (rebote tras −30 % en 24 h; 9 casos en entrenamiento, 38 en prueba, media +16,5 %) y `reddit_narrativa → solana` (+13,5 % → +7,1 %).

Siguiente paso: el recolector (`trader-memes recolectar`) registra cada pool nuevo desde que nace, vivo o muerto. Con 2–4 semanas, `completar` + `backtest --recolectados` da un universo sin sesgo de supervivencia.
