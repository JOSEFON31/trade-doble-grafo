# Doble grafo para agentes de trading

Réplica propia, en Python y SQLite (el núcleo no tiene dependencias; el servidor MCP usa el paquete `mcp`), del doble grafo con el que ARTEX coordina agentes, adaptada a trading legal. Se hizo leyendo solo el esquema de base de datos publicado de ARTEX (`db/schema.sql`) y artículos públicos, sin clonar el repositorio ni copiar código: el lenguaje, el motor de base de datos, los tipos de nodo de trading y el reparto de crédito son nuevos.

## Qué replica de ARTEX

| ARTEX (Postgres) | Aquí (SQLite) |
| --- | --- |
| `assets` (dominios, IPs, servicios) con claves únicas por tipo | `instruments` (mercado, sector, índice, ETF, acción, cripto, FX) con `nkey` calculada por código |
| `explorations` con `round_no` | `explorations` con `round_no` |
| `exploration_nodes`: begin, goal, intent, fact, finding, hint, digest, con estados válidos por tipo | `nodes`: los mismos + `proposal` y `outcome` para operaciones |
| `exploration_edges`: spawns, derived_from, yields, proves, covers | `edges`: las mismas, con reglas de qué tipo puede enlazar con cuál y sin ciclos |
| `exploration_anchors` (nodo ↔ activo) | `anchors` (nodo ↔ instrumento) |
| `task_constraints` allow/deny | `constraints` allow/deny |
| Índice de frontera sobre intenciones abiertas + `FOR UPDATE SKIP LOCKED` | Índice de frontera + `BEGIN IMMEDIATE` para reclamar de forma atómica |
| `cold_since_round` + nodos `digest` | Igual |
| Checkpoints del planificador (20 versiones, 64 pendientes, 64 KiB) | `planner_handoffs` con los mismos límites |

## Qué añade para trading

- **Point-in-time:** cada nodo guarda `available_at` y no puede derivarse de evidencia posterior. Esto evita usar datos del futuro en los backtests.
- **Inmutabilidad:** hechos, hallazgos, propuestas y resultados no se editan, y cada nodo guarda un hash SHA-256 de su contenido (`verify_integrity()`).
- **Crédito realizado:** `record_outcome()` reparte la ganancia o pérdida neta hacia atrás (resultado → propuesta → hallazgos → hechos → intenciones) y `credit_by_owner()` dice qué agentes aportan valor.
- **Errores visibles:** si un trabajador falla, la intención queda `blocked` con el motivo, en vez de perderse.

## Uso rápido

```python
from doblegrafo import DoubleGraph, Planner, Worker, Result

g = DoubleGraph("trader.db")
spy = g.upsert_instrument("etf", "SPY", "ARCA", tradable=True)
eid, goal = g.create_exploration("Cartera del día")

planner = Planner(g, eid, goal)
planner.run_round()                      # crea intenciones para lo no cubierto

def analizar(g, intent):                 # aquí iría el cálculo real o la llamada a Claude
    return [Result("fact", {"symbol": intent.payload["symbol"], "close": 590.1},
                   available_at="2026-11-18T21:00:00Z")]

Worker(g, eid, "analista", {"analyze": analizar}).run_until_empty()
```

## Conectarlo a Claude Code en tu PC (plan Pro)

1. Instala Python 3.10+ y, dentro de esta carpeta: `pip install -e .`
2. Abre Claude Code en esta carpeta. El archivo `.mcp.json` registra el servidor `trader` automáticamente (Claude Code te pedirá confirmarlo la primera vez). También puedes registrarlo a mano: `claude mcp add trader -- python -m doblegrafo.mcp_server`
3. Comprueba con `/mcp` que `trader` aparece conectado.
4. Registra tus instrumentos una vez, por ejemplo: "registra SPY y QQQ como ETFs operables".
5. Ejecuta el ciclo con el comando `/ciclo-diario`.

La base de datos queda en `~/.trader/trader.db` (cámbiala con la variable `TRADER_DB`).

### Herramientas que ve Claude

| Herramienta | Para qué |
| --- | --- |
| `iniciar_ciclo`, `estado_ciclo` | Abrir y revisar el ciclo |
| `registrar_instrumento` | Añadir instrumentos al grafo de mercado |
| `ronda_planificador`, `guardar_pendientes`, `resumir_ramas_frias`, `agregar_pista` | Planificador |
| `reclamar_intencion`, `registrar_resultado`, `proponer_operacion`, `terminar_intencion` | Trabajadores |
| `consultar_instrumento`, `linaje`, `credito_por_agente` | Consultas |

No existe ninguna herramienta para aprobar o ejecutar órdenes, registrar ganancias, cambiar restricciones ni editar nodos ya escritos. Las propuestas quedan `pending` hasta que exista el gestor de riesgo (código, fase 2 del plan). El servidor además exige que cada hecho tenga `fuente`, que cada hallazgo derive de evidencia y que solo el agente que reclamó una intención pueda cerrarla.

### Subagentes incluidos (`.claude/agents/`)

- `planificador`: abre el ciclo, corre rondas y guarda pendientes.
- `analista`: toma intenciones "analyze", trae datos reales y registra hechos y hallazgos.
- `estratega`: toma intenciones "propose" y propone operaciones solo con evidencia sólida.

## Gestor de riesgo y paper trading

El gestor de riesgo (`doblegrafo/risk.py`) es código fijo que aprueba, recorta o veta cada propuesta. Sus límites están en `~/.trader/limites.json`, que se crea con estos valores la primera vez y solo tú editas:

| Límite | Valor por defecto |
| --- | --- |
| Riesgo por operación (entrada − stop) | 0,5 % del capital (la mitad si la caída supera 10 %) |
| Exposición por instrumento | 10 % del capital |
| Exposición total | 100 % (sin apalancamiento) |
| Pérdida del día | 2 % → no se abren operaciones |
| Caída desde el máximo | 20 % → kill switch |
| Precio de llenado | ±10 % del cierre previo, si no la orden se cancela |
| Antigüedad del precio | máx. 5 días |
| Tipos permitidos | ETF y acciones; sin ventas en corto |

El broker de paper (`doblegrafo/paper.py`) usa precios diarios reales y simula con honestidad: las órdenes decididas tras el cierre de un día se llenan a la apertura del siguiente, con deslizamiento (5 pb por defecto) y comisión configurable; los stops se revisan con el mínimo del día y, si el mercado abre por debajo, se sale a la apertura. Cada cierre registra su ganancia o pérdida neta en el grafo y reparte el crédito entre los agentes que originaron la compra.

### Rutina diaria en tu PC

1. Primera vez: `trader-ejecutor --capital 10000` (capital ficticio de paper).
2. Cada día, tras el cierre de EE. UU.: en Claude Code, `/ciclo-diario` (analiza y propone).
3. Después: `trader-ejecutor` (baja precios de Stooq, llena órdenes, revisa stops y pasa las propuestas por el gestor de riesgo). Puedes programar ambos con el Programador de tareas de Windows o cron.
4. Si salta el kill switch, revisa qué pasó y solo entonces: `trader-ejecutor --reset-kill-switch`.

Sin internet o sin Stooq puedes cargar precios desde CSV: `trader-ejecutor --csv SPY=spy.csv --sin-descarga`.

Claude ve la cartera con `estado_cartera` y los motivos de cada veto con `decisiones_riesgo`, pero no puede aprobar, ejecutar ni cambiar límites. `.claude/settings.json` además le niega editar `~/.trader/`, usar `sqlite3` y reiniciar el kill switch.

## Simulador con datos históricos

`trader-backtest` simula años de mercado en segundos con las mismas piezas que el paper trading: doble grafo, gestor de riesgo, llenado a la apertura siguiente, costes y stops. Corre en memoria, no toca tu cartera de paper y no gasta tu plan de Claude, porque las estrategias son reglas deterministas.

```bash
trader-backtest --descargar SPY QQQ IWM EFA TLT GLD   # baja históricos de Stooq (una vez)
trader-backtest --estrategia todas                    # walk-forward de las 4 estrategias
trader-backtest --estrategia momentum --modo simple --params '{"lookback": 63}'
trader-backtest --sintetico                           # datos inventados, solo para ver que todo corre
```

Cómo evita engañarse:

- **Sin datos del futuro:** la estrategia solo ve barras hasta el cierre del día de decisión y la orden se llena al día siguiente.
- **Walk-forward:** elige parámetros con 3 años y los prueba en el año siguiente, que no vio; luego avanza un año. Solo cuenta la curva fuera de muestra.
- **Holdout:** los últimos 12 meses quedan reservados. Úsalos una sola vez al final con `--usar-holdout`.
- **Sharpe deflactado:** cuenta todas las pruebas hechas (también las de Claude) y da la probabilidad de que el Sharpe no sea suerte. Por debajo de 95 % se marca como no fiable.
- **Referencia:** cada resultado se compara con comprar y mantener el primer símbolo.

Estrategias incluidas: `comprar_mantener`, `momentum`, `cruce_medias` y `reversion`. Claude puede probar variantes con la herramienta MCP `lanzar_backtest` (nunca usa el holdout y cada prueba queda contada) y con el comando `/evolucion-semanal`.

Nota: con los límites por defecto (10 % por instrumento) y pocos instrumentos, el sistema estará poco invertido. El simulador muestra la "exposición media" para que lo veas; con unos 10 ETFs puede llegar a invertir el 100 %.

## Pruebas

```bash
python -m unittest discover -s tests -v
```

36 pruebas: doble grafo, servidor MCP de punta a punta, gestor de riesgo, paper trading y simulador (sin datos del futuro, determinismo, límites de riesgo respetados, ventanas walk-forward sin solapes, holdout excluido, Sharpe deflactado más exigente con más pruebas, CLI).

## Siguiente paso

Descargar históricos reales de un universo de ETFs, correr el walk-forward y, solo con lo que pase, arrancar el paper trading de al menos 3 meses.

## Licencia

ARTEX es AGPL-3.0. Aquí no se incluye código suyo, solo se reimplementó la estructura de datos de forma independiente.

## Bot de memecoins en Solana con grafo (`trader-memes`, solo simulación)

Grafo de tokens ↔ narrativas de meme (perros, gatos, ranas, IA, política, Elon, famosos, animales virales, cultura de internet, Solana) ↔ fuentes de atención (Reddit por token y por narrativa, Wikipedia, GDELT si responde) ↔ señales. La arista `señal → narrativa` lleva el **crédito**: retorno medio neto de costos de las compras que esa señal disparó en esa narrativa, aprendido solo con el tramo de entrenamiento y vuelto a medir fuera de muestra. Así se ve qué noticias o memes movieron el precio de verdad y cuáles no.

```bash
trader-memes descargar --dias 200 --max-tokens 120   # ~1–2 h (GeckoTerminal pide ~6 s por llamada), ~20–40 MB
trader-memes backtest                                # entrena en el 60 % inicial y prueba en el 40 % final
trader-memes recolectar --minutos 15                 # registra pools nuevos según nacen (universo sin sesgo)
trader-memes completar --dias-min 2                  # baja velas de los recolectados, vivos o muertos
trader-memes backtest --recolectados                 # backtest sobre ese universo
```

Datos en `~/.trader/memes` (cámbialo con `MEMES_DATOS`). Fuentes gratuitas sin clave: GeckoTerminal (velas por hora ~6–7 meses, por día ~1 año; info anti-rug), arctic-shift (Reddit histórico: se baja el subreddit completo y se cuentan menciones en local), Wikimedia pageviews y GDELT (a menudo vacío).

Costos que se cobran siempre: 0,25 % de comisión del DEX por lado, impacto de un pool x·y=k (tamaño / (liquidez/2)), 0,5 % de slippage por latencia por lado, gaps en los stops y 0,10 USD de priority fee + Jito por transacción (`--fee-fijo`). Filtros anti-rug: mint y freeze authority revocadas, top 10 holders ≤ 50 %, creador ≤ 10 %, sin honeypot, liquidez mínima.

**Resultado (2026-12-02, detalle en `docs/resultados_memes.md`):** fuera de muestra no le gana al azar (percentil ~0,41 en los tres escenarios de fee); el +1.264 % dentro de muestra es sobreajuste.

**Límites (honestos):** el universo histórico son tokens vivos hoy (sesgo de supervivencia; la mayoría de memecoins muere o es rug pull), y los filtros anti-rug miran el estado actual del token. Por eso el informe compara contra entradas al azar en los mismos tokens y da la tasa de rug por operación que bastaría para borrar la ganancia. En datos de ruido puro (tests) la estrategia queda en el percentil ~0,5 del azar, como debe ser. Nada de esto ejecuta operaciones reales; tampoco hay bundling, sniping de lanzamientos ni nada que mueva el precio.

### Bot en tiempo real (`trader-memes-vivo`)

```bash
python -m doblegrafo.memes_vivo correr            # bot + recolector + visor en http://127.0.0.1:8787
python -m doblegrafo.memes_vivo instalar-inicio   # Windows: arranca solo al encender el PC (carpeta Inicio)
python -m doblegrafo.memes_vivo quitar-inicio
```

Arranca con 1 SOL **simulado** (modo papel) sobre precios reales: momentum (≥ 15 % en 6 h con volumen ≥ 2×) sobre el grafo de narrativas, salida +300 % / −35 % / 72 h, 10 % por operación (precios revisados cada minuto), hasta 4 posiciones. Si momentum acumula ≥30 operaciones en sombra con media negativa, deja de comprar y solo mide hasta que vuelva a ganar, anti-rug con top 10 ≤ 70 %. Es la combinación que dio x13 fuera de muestra en el torneo, **sin validar sin sesgo de supervivencia**. El visor solo escucha en 127.0.0.1 y solo puede pausar o reanudar.

**Radar de pump.fun: aprende aunque no compre** (`memes_radar.py`, base `vivo/radar.db`; se apaga con `--sin-radar`). Mientras el bot espera, un segundo hilo:

- Lee pump.fun cada 90 s, tanto monedas en la curva como graduadas. Anota cada moneda la primera vez que pasa 30k, 100k o 500k de market cap, con su ficha: edad, redes, creador y su historial, velocidad, narrativas y si es copia de otro ticker.
- Abre una **operación en sombra** por cada señal, se compre o no. La salida es escalonada: 1/3 a x3, 1/3 a x10 y el resto con trailing 50 %, con stop −60 % y un máximo de 3 días. Cuenta los costos de la curva (1,25 % más impacto) o de la DEX. Las monedas que mueren y salen del feed se consultan una por una para cerrar su sombra (si no, solo cerrarían las ganadoras).
- Acepta monedas lanzadas en pump.fun (mint `…pump`) y tokens de otro origen en PumpSwap solo si su pool tiene ≥ 20k USD de liquidez y un market cap ≤ 100× esa liquidez. Un pool graduado con menos de 2k USD cuenta como vaciado: su "subida" no se puede cobrar. Los x1.000 que dan los pools vacíos son trampas.
- A las 72 horas hace la **autopsia**: x100, x10 (ganadora), x3, lateral o muerta. Con eso entrena un patrón k-NN (lift frente a la tasa base) y muestra en el visor las que **se escaparon** con sus "gemelos" del pasado.
- Lleva un **grafo de wallets**: las que compraron antes de que el radar viera la moneda. Una wallet cuenta como ganadora con ≥3 monedas, ≥40 % de acierto y racha ≥2, sin contar al creador. Copiar llega tarde y los insiders pueden vender encima de los que copian, así que esta señal también tiene que ganarse su crédito en sombra.
- Una señal solo pasa a **activa** con ≥30 sombras cerradas en 30 días, media positiva y mejor que `radar_base` (comprar todo lo que entra al radar). Entonces compra en papel el 3 % del capital, hasta 6 posiciones. También mide en sombra las señales por hora del bot (momentum, contagio, etc.).

**Cartera "recién nacida" (simulada, 10 SOL).** Desde el 2026-12-08 las compras por momentum están apagadas (`comprar_momentum=False`; se siguen midiendo en sombra). En su lugar el radar simula una cartera de 10 SOL que pone 0,5 SOL en cada moneda de pump.fun que pasa 30k de market cap con menos de 2 h de vida. Al duplicar vende el 75 %; el 25 % restante queda como billete de lotería (se cobra si cae a la mitad después de hacer ≥ 20x, se da por perdido si cae bajo el 2 % de la entrada, o vence a los 30 días). Antes de duplicar sale en −50 % o a las 72 h. Desde el 2026-12-09 solo entra si la moneda tiene ≥ 3.000 USD de liquidez (o sigue en la curva sin dato de liquidez): Metrav y SONWIZ eran pools de PumpSwap casi vacíos que mostraban 40k de market cap. También vende todo (lotería incluida) si, tras 30 min dentro, la moneda tiene menos de 10 compras+ventas o menos de 300 USD operados en los últimos 30 min. Sus precios se refrescan cada ciclo (90 s).

**Cartera "rápida" (simulada, 10 SOL, `memes_rapida.py`).** Solo monedas de pump.fun aún en la curva, con ≤ 60 min de vida y entre 3k y 25k USD de market cap (temprano en la curva). Entra por volumen de los últimos 5 min (≥ 800 USD y ≥ 15 % del market cap, ≥ 20 compras de ≥ 8 wallets, compras/ventas ≥ 1,3, precio no bajando) con 0,5 SOL, y sale a +40 %, −20 %, 20 min, o antes si tras 5 min dentro se apaga la actividad (< 5 compras+ventas o < 150 USD en 5 min). Una llamada a `pools/multi` por ciclo (~90 s): llega tarde frente a los bots de pump.fun.

**Cartera "relámpago" (simulada, 10 SOL, `memes_relampago.py`, 2026-12-09).** Juan pidió operar como los bots que entran y salen rápido. Escucha en vivo: PumpPortal (gratis) avisa de cada moneda nueva y Helius (`logsSubscribe`, una suscripción por curva, hasta 150 a la vez) trae cada compra y venta (TradeEvent de pump.fun). Los trades de PumpPortal piden fondear una wallet suya con SOL real: no se usan. Descarta las monedas "mayhem" (2.000 millones de tokens, sin SOL real en la curva). Cliente websocket con la biblioteca estándar. Sin clave de Helius no arranca. Helius cobra 2 créditos por cada 0,1 MB recibido por websocket (el plan gratis trae 1 M al mes): la cartera lleva la cuenta (se ve en el visor). Juan pidió no poner tope (`creditos_dia=0`): si Helius corta, la relámpago reintenta cada 2 min, la rápida y la recién nacida siguen con GeckoTerminal cada 90 s y la lectura de curvas pasa al nodo público de Solana. Por el mismo canal, la rápida y la recién nacida (mientras la moneda siga en la curva) reciben el precio de sus posiciones al instante; la revisión cada 90 s queda de respaldo. Entra con 0,5 SOL en monedas de ≤ 10 min cuando en 30 s hay ≥ 8 compras de ≥ 6 wallets (sin el creador), ≥ 2 SOL netos y compras/ventas ≥ 1,5, con 3–50 SOL reales en la curva; sale a +30 %, −15 %, trailing 10 % tras +15 %, 20 s sin operaciones o 3 min. Cada orden se llena 1,5 s después (al precio de la siguiente operación), con la fórmula de la curva, 1 % de comisión por lado y 0,0005 SOL de red. No compite con los bots que compran en el mismo bloque: mide si salir en segundos sirve desde un PC. `--sin-relampago` la apaga.

**Precio directo de pump.fun (`pump_curva.py`, 2026-12-09).** La rápida y la recién nacida leen la cuenta de la curva de cada moneda en Solana (una llamada `getMultipleAccounts` para hasta 50 monedas): el precio sale del contrato (con el supply del mint: hay monedas de 1.000 y de 2.000 millones de tokens) y no compran si la curva tiene menos de 3 SOL reales (Lone tenía 236 compras de bots y 0 SOL). RPC: `HELIUS_API_KEY` o `vivo/helius.json` (`{"api_key": "..."}`, solo en el PC, nunca en el repo); sin clave, el nodo público.

**Modo real (apagado por defecto).** `python -m doblegrafo.memes_vivo plantilla-real` crea `vivo/real.ejemplo.json`. Solo se activa si lo renombras a `real.json`, pones `"activar": true`, escribes la frase exacta `ENTIENDO QUE PUEDO PERDER TODO` y apuntas `keypair` a tu archivo de llave local (formato Solana CLI); además hace falta `pip install solders`. Compra y vende vía Jupiter firmando en tu PC; nunca usa más de `max_sol` y deja de abrir posiciones si pierde más de `max_perdida_dia` en el día. La llave nunca sale de tu PC: no la pongas en el repo ni la pegues en ningún chat. Usa una wallet aparte con solo lo que estés dispuesto a perder.


**Plan A (2026-12-10, aprobado por Juan).** Tras 24 h: relámpago 10 → 0,48 SOL (316 ops, media 0,94x), rápida 10 → 0,70 (154 ops, 0,88x), recién nacida 10 → 0,36 (las 20 compradas recién graduadas se fueron a ~0; las 4 en curva, +0,34 SOL). Cambios: la relámpago ya no compra (`--relampago-compra` la reactiva) y su canal solo sirve el precio en vivo y registra todos los lanzamientos de pump.fun (tabla `lanzamientos` en `relampago.db`); la rápida queda pausada (`ReglasRapida.activa`); la recién nacida solo compra en la curva y empieza una etapa nueva con 10 SOL.

**Grafo de narrativas (`memes_narrativa.py`, idea de Juan).** "Cuando una moneda va a pegar salen muchas copias con el mismo nombre; la que pega suele ser la primera, o la primera que se gradúa." Agrupa monedas por nombre/ticker normalizado (componentes conexas) y mide si gana la primera lanzada o la primera graduada (contra el azar 1/tamaño), si las originales con copias pegan más que las solas, y cuánto rinde comprar la original cuando nace su 3.ª copia. `python -m doblegrafo.memes_narrativa [radar.db]`.

**Cartera "narrativa" (papel, 10 SOL, 2026-12-10, Juan: "para mí un 42 % es bueno, aplícalo").** Compra 0,5 SOL de la primera moneda que se gradúa en un grupo de ≥ 3 con el mismo nombre (72 h), entre 15 min y 12 h después de graduarse, si vale ≥ 25k y ≥ 50 % de lo que valía al graduarse (los rugs vacían el pool a los 2–5 min). Al duplicar vende 75 % y deja 25 % de lotería; stop −40 %, 72 h. El radar ya no guarda saltos x100 a varios millones entre dos lecturas (precios rotos como VIDA y AU79) y borra los que ya había.
