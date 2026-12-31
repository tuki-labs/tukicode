# TukiCode

<div align="center">
  <img src="./media/tukilogo.png" alt="TukiCode Logo" width="100"/>
  <h3>Stable Release v1.4.0</h3>
</div>

**TukiCode** es un agente de programacion CLI de codigo abierto construido en Python. Funciona localmente con Ollama o en la nube con OpenRouter, Gemini y Anthropic. Cuenta con una arquitectura completamente asincrona diseñada para un alto rendimiento y capacidad de respuesta.

![TukiCode muestra el cambio exacto en un archivo de Python y pide permiso antes de escribirlo](./media/tukicode-shows-changes-before-approval.png)

![TukiCode corrige un error y ejecuta las pruebas, con su salida en la Consola en Vivo](./media/tukicode-fixes-bug-and-runs-tests.png)

---

## Novedades

- **Búsqueda de código rápida en Rust (`tuki_native`)** - La búsqueda de código y de archivos lee en paralelo desde Rust, sin bloquear la interfaz. Las instalaciones sin el módulo usan la misma búsqueda en Python.
- **Múltiples llamadas a herramientas** - El agente acepta varias llamadas por turno y las ejecuta en orden.
- **Prompt Caching Integrado** - Soporte nativo para caché de contexto con Anthropic, disminuyendo el costo de tokens y mejorando radicalmente el tiempo de respuesta (TTFT).
- **Smart Background Shell** - Los comandos que tardan demasiado ya no fallan por timeout; se relegan transparentemente a un proceso en segundo plano (con monitoreo Anti-Loop inteligente) mientras la interfaz sigue mostrando su progreso en vivo.
- **Multiplataforma Auténtica** - El motor de prompts detecta dinámicamente tu sistema operativo (Windows, macOS, Linux) para adaptar los comandos de shell y las rutas de forma automática.
- **Bucle ReAct Optimizado** - La compresión de memoria de contexto ahora es no bloqueante (asíncrona), evitando que la interfaz se congele. Se previene la inflación del historial truncando salidas largas de herramientas, y el mecanismo anti-loop es más estricto para ahorrar llamadas a la API.
- **Arquitectura Asincrona** - Todos los clientes LLM utilizan metodos asincronos nativos (httpx, asyncio) para ejecucion no bloqueante y transmision mas rapida.
- **Separacion MVC** - La logica de negocio, el cambio de modelos de IA y las interacciones con la base de datos estan aisladas en un Controlador dedicado, completamente separado de la capa de interfaz de usuario.
- **Planificador Estructurado** - El planificador del agente impone estrictamente salidas estructuradas en JSON para generar planes de implementacion precisos paso a paso.
- **TUI Completa** - Interfaz a pantalla completa (Textual) con panel de chat, explorador de archivos y Consola en Vivo.
- **Terminal Interactiva (PTY)** - Pseudo-terminal real para servidores de larga duracion y comandos interactivos.
- **Soporte Multi-Proveedor** - Ollama (local), OpenRouter, Gemini, Anthropic.

---

## Instalacion

### Windows (PowerShell)

```powershell
iwr https://tukicode.site/api/install.ps1 | iex
```

Descarga `tuki.exe` a `%LOCALAPPDATA%\TukiCode\bin` y lo añade a tu PATH.

### macOS

```bash
curl -fsSL https://tukicode.site/api/install.sh | bash
```

**Primera ejecucion en macOS:** Si ves una advertencia de seguridad, ejecuta:

```bash
xattr -d com.apple.quarantine ~/.local/bin/tuki
```

### Linux

```bash
curl -fsSL https://tukicode.site/api/install.sh | bash
```

Tanto macOS como Linux instalan `tuki` en `~/.local/bin` y actualizan tu perfil de shell automaticamente.

### Desde el codigo fuente (Cualquier SO)

```bash
git clone https://github.com/tuki-labs/tukicode.git
cd tukicode
pip install -r requirements.txt
python tuki.py chat
```

---

## Inicio Rapido

```bash
# 1. Configura tu proveedor de IA
tuki config --setup

# 2. Inicia el agente
tuki chat
```

---

## Configuracion

```bash
tuki config --setup     # Asistente interactivo
tuki config             # Mostrar configuracion actual
```

### Modelos gratuitos recomendados (via OpenRouter)

| Modelo | Notas |
|---|---|
| `tencent/hy3-preview:free` | Recomendado: mejor uso de herramientas en nivel gratuito |
| `moonshotai/kimi-k2.5` | Razonamiento rapido |
| `deepseek/deepseek-chat-v3.2` | Tareas de programacion solidas |

> TukiCode requiere modelos con **soporte nativo para llamadas a herramientas** para la funcionalidad completa del agente.

---

## Modos de Operacion

TukiCode tiene tres modos de operacion distintos, seleccionables mediante tabs en la TUI. Cada uno enruta tu entrada a traves de un pipeline diferente en `core/controller.py`.

| Modo | Tab | Pipeline | Ideal para |
|---|---|---|---|
| **Chat** | Chat Mode | `AgentLoop.run_turn()` directo | Preguntas rapidas, arreglos aislados, explicaciones |
| **Plan** | Plan Mode | `Planner` → muestra pasos → **pide confirmacion** → `Executor` | Tareas de varios pasos donde quieres revisar antes de ejecutar |
| **Build** | Build Mode | `Planner` → **muestra pasos** → `Executor` inmediatamente | Generacion autonoma de proyectos completos sin interrupciones |

### Chat Mode

El agente recibe tu mensaje y entra directamente al loop ReAct. Piensa, llama herramientas, observa los resultados y repite hasta producir una `FinalResponse`. No se genera un plan estructurado: el modelo decide cada accion en tiempo real.

### Plan Mode

1. Tu mensaje se envia a `Planner.generate_plan()`, que llama al LLM y devuelve un array JSON de pasos atomicos.
2. El plan se muestra en pantalla y el agente **se pausa**, preguntando `"¿Deseas ejecutar este plan? (y/n)"`.
3. Si confirmas, `Executor.execute_plan()` ejecuta cada paso secuencialmente via `AgentLoop.run_turn()`, con evidencia de herramientas y una revisión estructurada independiente antes de completar cada paso. Un paso no verificado bloquea los siguientes; una interrupción lo deja pendiente. Solo se reintentan errores de transporte anteriores a cualquier herramienta.

### Build Mode

1. Si este proyecto tiene un plan sin terminar, TukiCode lo muestra y pregunta si quieres reanudarlo. Los planes se guardan en la carpeta de datos de TukiCode, nunca dentro del proyecto.
2. Si no hay plan previo, `Planner.generate_plan()` se invoca automaticamente. El plan generado se **muestra** en el chat antes de comenzar.
3. `Executor.execute_plan()` arranca inmediatamente, **sin pedir confirmacion**.

> **¿Cuando usar Build vs Plan?** Usa **Plan** cuando quieras revisar y aprobar la estrategia primero. Usa **Build** cuando confies en el agente para construir de forma autonoma y prefieras velocidad.

---

## Comandos de Chat

| Comando | Descripcion |
|---|---|
| `/help` | Lista todos los comandos disponibles |
| `/setup` | Abre el asistente de configuracion dentro del chat |
| `/model` | Cambia el modelo de IA |
| `/autonomy [low\|medium\|high]` | Controla la frecuencia con la que el agente pide confirmacion |
| `/risk [low\|medium\|high]` | Fija el riesgo maximo permitido (por defecto `high`; escribir archivos y ejecutar comandos requiere `high`) |
| `/copy [n\|all]` | Copia el último bloque de código, el bloque `n` o la respuesta entera |
| `/history` | Muestra las sesiones recientes |
| `/new` | Guarda esta conversación y empieza otra |
| `/undo` | Deshace los cambios de archivos de la última petición, con o sin Git. Repítelo para retroceder más. Los archivos que cambiaste después no se tocan, y los cambios hechos por comandos no se incluyen |
| `/clear` | Limpia la pantalla; la conversación continúa |
| `/exit` | Sale y guarda la sesión |

### Atajos de teclado

| Atajo | Acción |
|---|---|
| `Enter` / `Ctrl+J` | Envía el mensaje / empieza otra línea. El texto pegado conserva todas sus líneas |
| `RePág` / `AvPág` | Desplaza el chat mientras escribes |
| `Tab` / `Mayús+Tab` | Cambia de panel; el activo tiene el borde azul |
| `/` | Vuelve al cuadro de mensaje desde otro panel |
| `Ctrl+S` | Detiene la petición al modelo o el comando en curso |
| `Ctrl+C` | Copia el texto seleccionado, cierra un diálogo o detiene al agente. Dos veces seguidas, sale |
| `Ctrl+B` | Muestra u oculta la Consola en Vivo |
| `Ctrl+L` | Limpia la pantalla |
| `Ctrl+↑` | Recupera el último mensaje para editarlo, sin enviarlo |

### Accesibilidad

- Todo funciona sin ratón. En ventanas pequeñas, desde 80×24, los paneles laterales ceden su sitio al chat.
- Las preguntas aceptan `y`, `yes`, `s`, `si`, `sí`, `n` y `no`. Con cualquier otro texto se vuelve a preguntar, en vez de decidir por ti.
- Pon `animations = false` en `[agent]` dentro de `tukicode.toml`, o la variable de entorno `TEXTUAL_ANIMATIONS=none`, para que la mascota no se mueva.
- Los caracteres de control de respuestas, archivos y comandos se hacen visibles, para que un comando no pueda ocultar una parte de sí mismo.

---

## Requisitos

- Python 3.11+
- Uno de los siguientes:
  - **Ollama** ejecutandose localmente (`ollama serve`)
  - Clave API para **OpenRouter**, **Gemini**, o **Anthropic**

---

## Búsqueda nativa (`tuki_native`)

`tuki_native` es una pequeña extensión en Rust, conectada a Python con PyO3. Tiene dos funciones: `search_code` y `find_files`. Leer miles de archivos es la única tarea en la que Python tarda segundos; el resto del turno se pasa esperando al modelo, así que se queda en Python, donde es más fácil de leer y cambiar.

- Los archivos se leen en paralelo y los resultados llegan siempre en el mismo orden.
- Python sigue funcionando mientras tanto, así que la interfaz y `Ctrl+S` responden.
- En un repositorio de Git, al buscar contenido se omiten los archivos excluidos por `.gitignore`, y se avisa al agente si no encuentra nada.
- Los archivos que suelen guardar credenciales, como `.env` y las claves privadas, no se buscan salvo que los nombres.

Los binarios publicados la incluyen. Para comprobar tu instalación, ejecuta `tuki --version`. Para compilarla necesitas Rust: `pip install maturin` y después `pip install ./tuki_native`.

---

## Cómo funciona un turno

- **Una memoria que cabe.** Los mensajes, las llamadas, las definiciones de herramientas y el espacio para responder se cuentan dentro de la ventana de contexto del modelo. Primero se acortan los resultados antiguos, sin gastar peticiones. Solo después se resumen los mensajes antiguos, y tu petición se conserva siempre.
- **Las respuestas que llegan cortadas se continúan**, y una llamada incompleta nunca se ejecuta.
- **La repetición se juzga por los resultados.** Volver a pasar las pruebas después de un cambio es avanzar; releer el mismo archivo sin cambios, no. Tras varias acciones sin nada nuevo, el agente se detiene y dice qué falta.
- **Los cambios se muestran antes de que los apruebes.** Los archivos se escriben completos o no se escriben. Un archivo que cambiaste después de que el agente lo leyera nunca se sobrescribe.
- **Los errores de sintaxis nuevos** en archivos Python, JSON y TOML se comunican al modelo al momento, para que los corrija.

---

## Resumen de Arquitectura

```
tuki.py              <- Punto de entrada CLI (Typer)
tuki_native/         <- Búsqueda de código en Rust (PyO3)
core/
  controller.py      <- TukiController (Logica de negocio y gestion de LLM)
agent/
  loop.py            <- Bucle de razonamiento ReAct (Asincrono)
  planner.py         <- Planificador de salida JSON estructurada
  executor.py        <- Ejecutor de planes asincrono paso a paso
  clients...         <- Clientes API asincronos
tools/
  registry.py        <- Registro y despacho de herramientas
ui/
  app.py             <- Aplicacion TUI Textual
config.py            <- Gestor de configuracion TOML
```

Para documentacion tecnica mas profunda, consulta [ARCHITECTURE.md](./ARCHITECTURE.md).

## Verificación de pasos

Plan/Build exige resultados de herramientas y una revisión adicional del modelo (una llamada por paso). Si falta evidencia o falla el revisor, el plan se bloquea. La revisión reduce falsos éxitos, pero no demuestra corrección: incluye las pruebas del proyecto en cada paso. El límite de riesgo y la frecuencia de confirmación son ajustes independientes.

## Configurar OpenRouter

`tuki config --setup` y `/setup` muestran el enlace directo a [crear una clave](https://openrouter.ai/settings/keys). Las recomendaciones se consultan en el catálogo público de OpenRouter, ordenado por `coding-high-to-low` (índice de programación de Artificial Analysis), y se filtran por soporte de herramientas y chat. Los modelos sin puntuación quedan al final según OpenRouter; la posición no garantiza resultados en una tarea concreta.

La lista incluye precios base por millón de tokens de entrada/salida, contexto y hasta tres alternativas gratuitas. Puedes elegir por número en la consola o seleccionar una opción en la interfaz. La consulta no envía tu clave ni consume tokens. Si falla la conexión, se identifica el último catálogo guardado con su fecha; sin caché, se permite introducir el ID manualmente y se advierte que no se pudo comprobar la compatibilidad.

### Primer inicio y comprobación de acceso

`tuki` o `tuki chat` abre el asistente si todavía no se completó la configuración. Cancelarlo no marca el proceso como terminado. Las instalaciones nuevas guardan sus ajustes en una carpeta de usuario escribible; se conservan las rutas de instalaciones existentes y repositorios de desarrollo.

Antes de guardar un modelo de OpenRouter se valida la clave y se solicita una llamada de herramienta sintética. La llamada devuelta se inspecciona y nunca se ejecuta. No se envían archivos del proyecto. Esta comprobación usa como máximo 256 tokens de salida, con las tarifas y cuotas normales del modelo seleccionado. También se comprueba el acceso al abrir una nueva sesión de OpenRouter.

Un rechazo de acceso devuelve al selector; una clave rechazada vuelve a solicitarse. Un fallo de red permite reintentar o salir conservando la configuración anterior. No se cambia a un modelo de pago automáticamente. La disponibilidad del proveedor puede cambiar después de la comprobación; los errores posteriores muestran el motivo real del servicio.
