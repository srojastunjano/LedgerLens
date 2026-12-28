# Plan: LedgerLens como API

Estado: propuesta del 2026-12-27, pendiente de aprobación. Nada de esto está construido.

## 1. Objetivo del MVP

Una API de solo lectura, alojada a $0 al mes, que un agente pueda empezar a usar con dos cosas: la URL de la documentación y una API key.

El MVP está terminado cuando:

1. Un Claude Code sin contexto previo, con solo la URL y una key, resuelve al menos 7 de las 8 tareas de abajo y cita la fuente de cada número.
2. Un agente puede crear toda la infraestructura desde el repo siguiendo una guía, salvo los pasos manuales de la sección 7.
3. Superar el límite de una key devuelve 429, y una key revocada deja de funcionar en la siguiente petición.
4. El gasto del mes es $0.

Las 8 tareas (la respuesta correcta se fija a mano, desde el documento original, antes de la prueba):

1. Decir qué empresas hay y hasta qué fecha llegan los datos.
2. Dar los ingresos anuales de Johnson & Johnson del último 10-K.
3. Comparar esa cifra con la del año anterior.
4. Encontrar una cifra corregida después y dar el valor original y el nuevo.
5. Encontrar qué dice un documento sobre un riesgo concreto y citar el párrafo.
6. Listar las ventas de acciones de un directivo en un periodo.
7. Abrir la fuente exacta de una cifra y dar el enlace al documento de la SEC.
8. Preguntar por una empresa que no está y responder que no hay datos, sin inventar.

## 2. De dónde partimos

Medido en este Mac el 2026-12-27:

| Qué | Resultado | Consecuencia |
|---|---|---|
| Lógica de consulta | Las 6 herramientas MCP se pueden llamar como funciones normales | Se reutiliza; no hay que reescribir |
| REST y MCP en un proceso | Probado en un prototipo local | Una sola app sirve ambos |
| Memoria con el modelo de búsqueda | 285 MB | 256 MB no alcanza |
| Búsqueda completa | 105–136 ms | Suficiente; será más lenta en una base gratuita |
| Base actual | 346 MB; 188 MB al restaurarla sin el índice HNSW, que no se usa | Cabe en 1 GB |
| Tests | 578 pasan en 62 s | Buena red de seguridad; falta CI |
| Secretos en el historial de git | No se encontró ninguno | Se puede seguir en el repo público |

Hay que resolver antes de publicar:

- No hay keys, límites de uso ni tope de concurrencia.
- `block_id` cambia al reprocesar un documento, así que una cita guardada por un cliente se rompería.
- `setup-reader` falla al repetirse en un Postgres gestionado (`reader_role.py:52`).
- Algunos errores están escritos para quien opera el sistema, no para un cliente.
- Hay trabajo sin commit (`web.py`, `LedgerLens.command` y otros).

## 3. Arquitectura del MVP

```
Mac del dueño                            Nube
┌──────────────────────────┐   ┌─────────────────────────────────┐
│ discover → download →    │   │ Neon (Postgres 17 + pgvector)   │
│ process → index          │   │   public: datos, solo lectura   │
│ Postgres local           │──▶│   api: keys y contadores de uso │
│            `publish`     │   └───────────────▲─────────────────┘
└──────────────────────────┘                   │
                               ┌───────────────┴─────────────────┐
 Agentes ── Bearer key ───────▶│ Cloud Run: un contenedor        │
                               │   /v1/*  REST                   │
                               │   /mcp   MCP remoto             │
                               │   /openapi.json /docs.md        │
                               └─────────────────────────────────┘
```

El procesamiento sigue en el Mac. La nube solo sirve consultas.

### Decisiones propuestas

| Tema | MVP | Motivo |
|---|---|---|
| Framework | FastAPI | Genera OpenAPI a partir de los mismos tipos que validan la petición |
| Interfaces | REST y MCP desde las mismas funciones | El segundo cuesta poco y es lo que usan los agentes |
| Hosting | Google Cloud Run, 1 vCPU, 1 GiB, de 0 a 1 instancias | Corre el contenedor sin cambios y se apaga sin uso |
| Base | Neon Free, misma zona (Virginia) | 1 GB, despierta sola y al llegar al límite se detiene en vez de cobrar |
| Infra como código | Terraform, con el estado en un bucket de Google | Proveedores oficiales para ambos servicios; el de Neon está en beta |
| Deploy | GitHub Actions sin claves guardadas (OIDC) | Gratis en repo público |
| Keys | `llk_` + 32 bytes aleatorios; se guarda solo su SHA-256 | Se muestran una vez; se crean y revocan por CLI |
| Cabecera | `Authorization: Bearer` | Funciona con Claude Code, Codex y claude.ai |
| Rate limit | 60 por minuto y 2.000 por día por key, contados en Postgres | En memoria se perdería cada vez que la instancia se apaga |
| Roles de base | El lector actual y otro que solo lee keys y escribe contadores | La API nunca usa la cuenta dueña |
| Errores | RFC 9457 con `code`, `hint` y `retryable` | El agente puede corregirse solo |
| Cita pública | `block_ref` opaco y estable en lugar de `block_id` | Cambiarlo después rompería a los clientes |

### Endpoints

Todos GET. Las respuestas mantienen el tope actual de 40.000 caracteres y los campos `quoted_*`.

| Ruta | Herramienta actual |
|---|---|
| `/v1/companies` | `list_companies` |
| `/v1/companies/{ticker}/concepts` | `list_concepts` |
| `/v1/companies/{ticker}/figures` | `get_figures` |
| `/v1/search` | `search_documents` |
| `/v1/insider-trades` | `get_insider_trades` |
| `/v1/blocks/{block_ref}` | `open_source` |

Públicos, sin key: `/healthz`, `/openapi.json`, `/docs.md`, `/llms.txt`, `/skill.md`.

### Documentación para agentes

- **Para quien consume la API:** `/docs.md` (inicio rápido, conexión MCP por cliente, límites y errores), `/skill.md` (skill instalable) y `/llms.txt` (índice corto). El 401 enlaza a `/docs.md`.
- **Para quien la opera:** `docs/DEPLOY.md`, con comandos no interactivos y una comprobación por paso, y una skill `verify-api` como las que ya tiene el repo.
- **OpenAPI:** `openapi.json` va en el repo y el CI falla si no coincide con el código.

### Fuera del MVP

OAuth y ChatGPT web, registro automático, cobros, Redis, API gateway, dominio propio, paginación por cursor, SDKs, staging, panel de métricas, ingesta en la nube.

Limitación aceptada: 46 combinaciones de empresa, concepto y fecha tienen más de 100 cifras y no se podrán recorrer completas. La respuesta lo avisa con `truncated`. El cursor se puede añadir después sin romper nada.

## 4. El "gratis" y sus límites

| Límite | Cantidad | Al superarlo |
|---|---|---|
| Neon, almacenamiento | 1 GB, unas 8 empresas como J&J o 16 promedio | No se puede publicar más; las consultas siguen |
| Neon, cómputo | 100 CU-hora al mes, unas 13 h diarias activa al tamaño mínimo | La base se detiene hasta el mes siguiente |
| Neon, salida de datos | 5 GB al mes | Igual que el anterior |
| Cloud Run, CPU | 180.000 vCPU-segundos al mes, unas 50 h atendiendo peticiones | **Se cobra** |
| Cloud Run, salida | 1 GB al mes dentro de Norteamérica | **Se cobra**; fuera de esa zona también |
| Imágenes de contenedor | 0,5 GB | **Se cobra** (~$0,10/GB); se guardan 2 versiones |

Cloud Run exige tarjeta y no tiene un tope perfecto. Protecciones: máximo 1 instancia, timeout de 60 s y un tope de gasto de $5 que pausa el servicio. Google advierte que el tope actúa con retraso y que el exceso se paga. El peor caso estimado, con una instancia activa todo el mes y el tope fallando, son unos $64.

Alternativa sin tarjeta: Vercel Hobby con Neon. Se detiene en vez de cobrar, pero prohíbe el uso comercial, así que habría que migrar al vender.

## 5. Issues del MVP

Decisiones primero (mapa de wayfinder), construcción después.

### Decisiones

Ya decidido por el dueño (2026-12-28): se acepta usar tarjeta en Google Cloud, y él elige a mano quién recibe una key.

| Título | Tipo | Bloqueada por |
|---|---|---|
| Definir la cita pública estable (`block_ref`) | grilling | — |
| Probar los datos en Neon: restaurar, permisos y velocidad de búsqueda | task | — |
| Definir cómo se publican los datos sin cortar el servicio | prototype | Probar los datos en Neon |

Si la búsqueda en Neon resulta demasiado lenta, se revisa el tamaño de la base antes de construir.

### Construcción

| # | Título | Terminado cuando | Depende de |
|---|---|---|---|
| 1 | Ordenar el trabajo pendiente y crear el CI | Tests y lint pasan en GitHub Actions en cada push | — |
| 2 | Citas estables | Reprocesar un documento sin cambios de lectura conserva sus `block_ref` | Decisión de `block_ref` |
| 3 | API REST `/v1` con OpenAPI | Los 6 endpoints responden, validan y documentan sus errores | 1, 2 |
| 4 | API keys y rate limiting | Sin key 401; key revocada 401; exceso 429 con `Retry-After`; correcto con peticiones simultáneas | 3 |
| 5 | MCP remoto en `/mcp` | Claude Code se conecta con la misma key que REST y comparte sus límites | 4 |
| 6 | Contenedor | Arranca sin red ni `data/raw`, cabe en 1 GiB y no incluye `web.py` en la app servida | 3 |
| 7 | Terraform y deploy automático | Un agente lo crea desde cero con `docs/DEPLOY.md`; un push a `main` despliega | 5, 6, prueba en Neon |
| 8 | Comando `publish` | Sube los datos con un comando; los lectores ven la versión anterior o la nueva, nunca una mezcla; las keys no se tocan | 7, decisión de publicación |
| 9 | Documentación para agentes y skill `verify-api` | `/docs.md`, `/skill.md` y `/llms.txt` publicados, con ejemplos que se ejecutan en el CI | 5 |
| 10 | Prueba de aceptación con agentes | Se cumplen los 4 criterios de la sección 1 | 7, 8, 9 |

## 6. Después del MVP

Cada fase empieza por una señal, no por una fecha. Los costos son estimaciones y no incluyen impuestos ni abogados.

| Fase | Contenido | Empieza cuando | $/mes |
|---|---|---|---|
| 1. Beta privada | 5–10 usuarios gratis, keys a mano, medir el uso, borrador de términos | El MVP funciona | 0–10 |
| 2. Lista para cobrar | Base de pago con restauración, copias fuera del Mac, alertas, pagos, página de estado | 3 usuarios activos por semana durante 4 semanas y 2 que aceptan un precio | 50–110 |
| 3. Autoservicio | Ingesta programada en la nube, staging, keys automáticas al pagar, OAuth para MCP | 5 clientes de pago, o más de 2 h semanales de trabajo manual | 100–180 |
| 4. Escala | Segunda instancia, caché, objetivos de servicio | CPU de la base sobre 60 %, o el 95 % de las búsquedas no baja de 500 ms | 230–310 |
| 5. Empresas | Prueba de penetración, auditoría, SSO, SOC 2 | Un contrato lo exige y lo paga | Por proyecto |

Se suelen añadir demasiado pronto: Redis, API gateway, índice vectorial aproximado, réplicas y SOC 2.

### Antes de cobrar al primer cliente

- [ ] Restauración de la base probada; originales copiados fuera del Mac
- [ ] Contraseña por defecto de la cuenta superusuario cambiada
- [ ] Alertas de caída, errores, datos viejos y gasto
- [ ] Cobertura y fecha de los datos visibles en las respuestas
- [ ] Términos, privacidad, reembolsos y un canal de correcciones
- [ ] Aprobación escrita del proveedor de pagos: Paddle y Polar restringen productos de asesoría de inversión, y Polar también los que exponen datos personales públicos
- [ ] Consulta con abogado y asesor tributario

### Riesgos comerciales

- **Cobertura.** La competencia cubre miles de empresas y aquí el tope es 25. Hay que vender un nicho concreto.
- **Diferenciación.** financialdatasets.ai ya devuelve pasajes citados. La ventaja propia es que cada cifra lleva al bloque exacto del documento.
- **Legal, para consultar con un abogado:** nombres de personas en los Form 4 (privacidad), material de terceros dentro de los anexos y si la API contaría como asesoría de inversión. No usar SEC ni EDGAR en el nombre o el dominio.
- **Precios de referencia:** sec-api.io $49 individual y $199 empresa; financialdatasets.ai $200; EODHD $20–100. Prueba sugerida: $29–49 individual.

## 7. Lo que solo puede hacer el dueño

1. Crear la cuenta de Google Cloud con tarjeta. Pasarla a cuenta completa antes de que termine la prueba de 90 días, o Google detiene y luego borra los recursos.
2. Crear la cuenta de Neon (sin tarjeta) y una API key.
3. Iniciar sesión una vez con `gcloud`.
4. Aprobar el tope de gasto de $5.

El resto lo hace un agente.

## 8. Fuentes principales

- Cloud Run: [precios](https://cloud.google.com/run/pricing), [topes de gasto](https://docs.cloud.google.com/billing/docs/how-to/budgets-spend-caps), [prueba gratuita](https://docs.cloud.google.com/free/docs/free-cloud-features), [registro de imágenes](https://cloud.google.com/artifact-registry/pricing)
- Neon: [planes](https://neon.com/docs/introduction/plans), [Terraform](https://neon.com/docs/reference/terraform)
- Vercel: [Hobby](https://vercel.com/docs/plans/hobby), [términos](https://vercel.com/legal/terms)
- MCP con key fija: [Claude Code](https://code.claude.com/docs/en/mcp), [claude.ai](https://claude.com/docs/connectors/custom/add-unlisted.md), [Codex](https://learn.chatgpt.com/docs/extend/mcp.md), [ChatGPT, sin keys propias](https://developers.openai.com/apps-sdk/build/auth)
- Diseño: [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457.html), [formato de tokens de GitHub](https://blog.github.com/engineering/platform-security/behind-githubs-new-authentication-token-formats/), [OWASP API Top 10](https://api-security.owasp.org/editions/2023/en/0x11-t10)
- Comercial: [SEC, reutilización](https://www.sec.gov/privacy), [Paddle](https://www.paddle.com/help/start/intro-to-paddle/what-am-i-not-allowed-to-sell-on-paddle), [Polar](https://polar.sh/docs/merchant-of-record/acceptable-use), [sec-api.io](https://sec-api.io/pricing), [financialdatasets.ai](https://www.financialdatasets.ai/pricing), [EODHD](https://eodhd.com/pricing)

Sin verificar todavía: velocidad de búsqueda en Neon, memoria del contenedor en Linux, Cursor con key fija y si el tope de Google cuenta el uso gratuito.
