# Plan: empresas, ETFs e índices de UK y la UE

Propuesta del 2026-12-28, pendiente de aprobación. Nada está construido. Va en paralelo a `API_PLAN.md`.

## 1. Objetivo

Añadir una empresa de UK o la UE igual que una de EE. UU.: ticker y bolsa. Después, ETFs e índices, si las licencias lo permiten.

Las fases 1 y 2 están listas cuando:

1. AstraZeneca, Shell y ASML se añaden desde la página local: por su ticker de EE. UU. en la fase 1 y por el de Londres o Ámsterdam en la fase 2.
2. Ingresos, beneficio y activos de sus dos últimos informes anuales coinciden con el informe original.
3. Cada cifra y pasaje abre su bloque de origen.
4. Las empresas de EE. UU. siguen igual y pasan todas las pruebas.

## 2. Lo que se probó

Se pasaron tres informes anuales reales por el lector actual, sin cambiarlo y sin tocar la base.

| Informe | Cifras | Texto |
|---|---|---|
| AstraZeneca 2025 (UK) | 678, sin avisos | Bien: se conserva todo el texto visible. No detecta títulos |
| ASML 2025 (Países Bajos) | 640, sin avisos | Mal: 20.734 trozos de una línea. Hay que volver a unirlos |
| LVMH 2024 (Francia) | 566, 3 descartadas | Se lee bien, pero está en francés |

Los ingresos, el beneficio y los activos salieron con moneda y periodo. Falta compararlos uno a uno con el informe.

## 3. Fuentes

### Empresas

| Fuente | Qué da | Límites |
|---|---|---|
| **filings.xbrl.org** (recomendada para empezar) | Informes anuales con cifras etiquetadas. Gratis y sin key. Hoy no pone restricciones de uso | No es completa. Sin Alemania ni Irlanda. Conexión inestable: muchos intentos fallaron y hubo que repetirlos |
| **FCA NSM** (registro oficial de UK) | Informes y anuncios de UK. Permite cualquier uso legal | La API para programas está anunciada, sin fecha |
| **ESAP** (portal único de la UE) | Información de empresas y productos de inversión de la UE | Abre al público en julio de 2027. No se encontró información sobre una API |
| **SEC, formularios 20-F y 6-K** | Informe anual (20-F) y comunicados (6-K) de empresas europeas que cotizan en EE. UU. | Hoy los saltamos. Comprobado el 2026-12-28: AstraZeneca, Shell, HSBC, Unilever, ASML, SAP, Novo Nordisk y Sanofi los presentan. LVMH, Siemens y Nestlé no aparecen en la lista de tickers de la SEC. Hay muchos 6-K (HSBC: 543 en dos años): hará falta filtrarlos |

Informes por país y año de cierre 2025 en filings.xbrl.org: Reino Unido 554, Dinamarca 491, Suecia 356, Francia 184, Italia 125, España 122, Países Bajos 113.

filings.xbrl.org es un recopilador, no el regulador. El archivo es el que presentó la empresa. Hay que decidir si cumple la regla de "solo fuentes oficiales".

### ETFs e índices

| Qué | Situación |
|---|---|
| **ETFs de EE. UU.** | La SEC publica sus posiciones (formulario N-PORT). Es la vía limpia |
| **ETFs europeos (UCITS)** | No se encontró una fuente oficial única. Los datos están en la web de cada gestora. Las condiciones web de BlackRock (iShares) prohíben los robots y limitan el contenido a uso personal, no comercial |
| **Índices FTSE** | Las condiciones web de LSEG prohíben herramientas automáticas, incluso para uso personal. Usar o distribuir los datos exige licencia |
| **Índices STOXX** | Su página de condiciones no se pudo leer |

Consecuencia: no se automatizan webs de gestoras ni de proveedores de índices sin permiso. Un ETF que sigue un índice puede servir como aproximación de su composición.

## 4. Qué cambia en el código

- **Identificación.** Hoy todo depende de los números de la SEC (CIK). En Europa se usa el LEI. La tabla `entity_identifiers` ya lo admite.
- **Ticker → empresa.** OpenFIGI convierte ticker y bolsa en nombre. Funcionó con AZN, ASML y MC, pero no da el LEI. GLEIF da el LEI a partir del ISIN. Falta el puente: buscar por nombre y pedir confirmación, o pedir el ISIN.
- **Buscador de informes.** Uno nuevo para filings.xbrl.org, al lado del de la SEC.
- **Descarga.** `downloader.py` solo descarga documentos de la SEC (`source = 'edgar'`).
- **Duplicados.** Un mismo informe aparece en varios países (AstraZeneca en UK y Suecia). Se guarda uno.
- **Fechas.** El periodo del índice a veces es erróneo (Unilever) y la fecha de publicación viene vacía. El periodo se toma del propio informe.
- **Lector.** Unir las líneas cortadas en informes tipo ASML.
- **Idioma.** El modelo y la búsqueda por palabras son solo para inglés. Fase 2: solo informes en inglés.

### Empresas que presentan en los dos sitios

Se decide por tipo de documento, según lo que la empresa presenta de verdad:

- **Si presenta el informe anual en la SEC (20-F o 10-K), se usa la SEC.** Si no, el informe de UK o la UE. Solo se guarda un informe anual por ejercicio.
- **Estar en la lista de la SEC no basta.** BAE Systems aparece (BAESY), pero no presenta informes allí.
- **El ticker solo no identifica a la empresa.** `BA` es Boeing en EE. UU. y BAE Systems en Londres. HSBC es `HSBA` en Londres. El ticker se guarda con su bolsa, porque hoy la tabla no admite dos iguales.
- **La SEC no da el LEI** (vacío en las empresas revisadas), así que la unión se hace por nombre y la confirma el usuario una vez.

Prueba con AstraZeneca 2025: las 401 cifras IFRS que coinciden en concepto y periodo son idénticas en los dos informes. El de la SEC tiene 3.643 y el británico 530. El lector apartó 30 elementos del 20-F, por revisar.

El esquema general se ve en `docs/architecture.html` y el detalle del código en `docs/architecture-detail.html`.

## 5. Fases

1. **20-F y 6-K de la SEC.** Reutiliza lo que ya existe y cubre muchas de las grandes empresas europeas, incluida SAP.
2. **Las demás empresas de UK y la UE, informe anual en inglés.** Lo descrito en la sección 4.
3. **ETFs de EE. UU.** con N-PORT: posiciones con su fuente.
4. **Más documentos de UK** (semestrales, anuncios, operaciones de directivos), cuando la FCA abra su API.
5. **ETFs europeos e índices**, solo con permiso o licencia.
6. **Otros idiomas**: cambiar el modelo y volver a indexar todo.

La fase 2 no incluye resultados semestrales, anuncios ni operaciones de directivos.

## 6. Trabajo en paralelo con la API

- Primero, commit de lo pendiente. Después, una rama y una carpeta de trabajo por plan.
- Chocan en: `mcp_server.py`, `watchlist.py`, `web.py` y el número de la próxima migración (la 0008 ya está reservada para la búsqueda).
- `STATUS.md` pide terminar la búsqueda para 25 empresas antes de añadir más. Construir y probar con tres empresas en una base temporal no lo incumple. Cargar muchas, sí.
- El plan gratis de Neon admite 1 GB, y el límite actual es de 25 empresas y fondos. Más mercados llenan ambos antes.
- Publicar datos a terceros es más estricto que usarlos en privado. Cada fuente nueva se revisa antes de entrar en la API.

## 7. Decisiones

Tomadas el 2026-12-28:

- **Primero la SEC.** Solo si la empresa no presenta allí se busca en otra fuente.
- **De los comunicados se guardan los resultados financieros y las noticias importantes.** Los avisos rutinarios se omiten.
- Las primeras empresas de UK y la UE se elegirán más adelante.

Pendientes:

1. ¿Se acepta filings.xbrl.org como fuente? Recomendado: sí, guardando el archivo original y su huella.
2. ¿Solo inglés en la fase 2? Recomendado: sí.
3. ¿Qué se espera de un índice: su composición, sus reglas o su precio? El precio está fuera de alcance según el ADR 0002.

## 8. Fuentes consultadas

- https://filings.xbrl.org/docs/about y https://filings.xbrl.org/docs/api
- https://www.fca.org.uk/markets/primary-markets/regulatory-disclosures/national-storage-mechanism
- https://data.fca.org.uk/artefacts/NSM_Terms_of_Use.pdf
- https://www.esma.europa.eu/esmas-activities/data/european-single-access-point-esap
- https://www.lseg.com/en/policies/website-terms-of-use
- https://www.blackrock.com/corporate/compliance/terms-and-conditions (web corporativa; las de iShares UK no se pudieron abrir)
- https://www.sec.gov/files/ic-35962-fact-sheet.pdf
