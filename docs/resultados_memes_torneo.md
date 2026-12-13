# Torneo de estrategias de memecoins: ¿1 SOL → 100 SOL? (2026-12-02)

Datos: velas por hora 2026-04-22 → 2026-12-02, corte 2026-09-03 (prueba = 3 meses). Capital 72,5 USD (1 SOL). Universo: 13 tokens (top 10 holders ≤ 50 %) o 22 (≤ 70 %). 7 entradas × 5 tamaños × 3 variantes ≈ 100 combinaciones. Salidas elegidas solo con entrenamiento, purgando trades que cruzan el corte.

## Lo que pasó fuera de muestra (selección)

| Entrada | Tamaño | x prueba (13 tok.) | x prueba (22 tok.) | x prueba (22 tok., fee 0,5) | pct vs azar |
| --- | --- | --- | --- | --- | --- |
| rebote (−30 % en 24 h) | 25 % | 9,2 | 3,5 | 2,1 | 0,85–1,0 |
| rebote | todo dentro | 0,23 | 9,4 | 8,1 | 0,02–0,99 |
| momentum | 25 % | 5,8 | 13,2 | 8,5 | 0,95–1,0 |
| contagio de narrativa | 25 % | 10,3 | 0,72 | 0,36 | 0,19–0,97 |
| picos de Reddit (narrativa) | 25 % | 2,0 | 7,1 | 0,26 | 0,11–0,94 |
| Wikipedia | 25 % | 1,4 | 1,1 | 0,7 | 0,5–0,8 |
| grafo combinado | 25 % | 3,5 | 6,6 | 0,24 | 0,26–0,86 |
| tokens recién nacidos | — | 4 señales: sin muestra | | | |
| azar sin señal | 25 % | 1,26 | 1,0 | 0,24 | — |

## Lectura honesta

1. **Solo rebote y momentum con 10–25 % por operación le ganan al azar en las tres variantes.** El resto cambia de signo según el universo o los costos.
2. **Esos dos son justo los más expuestos al sesgo de supervivencia.** Comprar la caída solo funciona en tokens que se recuperaron; los que siguieron cayendo hasta morir no están en los datos. Lo mismo pasa con el momentum de los tokens que siguen vivos. El azar también usa tokens sobrevivientes, pero no compra específicamente las caídas.
3. **Comparaciones múltiples:** con ~100 combinaciones, algunas salen en el percentil 0,95–1,0 por suerte. Las filas no son monótonas con el tamaño (grafo con 22 tokens: x0,24 al 25 % y x29,9 al 50 %), señal de que dependen del orden de unos pocos trades.
4. **El Monte Carlo es optimista:** remuestrea 3 meses de trades de 13–22 tokens sobrevivientes. Por eso da P(x100) de hasta 99 %. Esa cifra NO es una probabilidad real.
5. **Todo dentro** (lo que haría falta para x100 rápido): con 5 % de rugs, P(perder ≥ 90 %) = 86–100 % en todas las entradas.

**Probabilidad realista de 1 SOL → 100 SOL en un año: no se puede estimar con estos datos, y cualquier cifra alta es producto del sesgo.** La de perderlo casi todo apostando fuerte es alta. Lo prudente si se sigue: rebote o momentum con 10 % por operación, primero en paper sobre el universo del recolector (tokens nuevos, vivos y muertos) durante 2–4 semanas.
