# A.D.A. Architecture (Advanced Desktop Assistant)

A.D.A es un asistente conversacional de escritorio con transcripción local opcional, chat local o en la nube y memoria persistente en SQLite. Arranca por texto sin cargar componentes de audio. Con `--speak`, Edge TTS es el motor de síntesis inicial y utiliza un servicio online; esa modalidad no es completamente local.

## Hexagonal core and microkernel

`ada.py` is the composition root and terminal facade, not the session policy
owner. `create_session()` registers adapters with `register_default_adapters()`
and constructs `ada_core.orchestrator.SessionOrchestrator`. `chat_loop()` owns
terminal input/rendering and delegates text, microphone, and optional speech
output to that orchestrator.

```text
Terminal / ada.py
    -> SessionOrchestrator (ada_core)
        -> ExtensionRegistry.execute(capability, operation)
            -> ReasoningPort / MemoryPort / STT / TTS / WebNavigationPort
                -> ada_adapters -> existing provider, SQLite, voice, browser modules
```

`ada_core` imports no SDK, SQLite, voice engine, or browser implementation.
Immutable request/response values cross its ports; adapter factories perform no
I/O at registration. The registry is a microkernel: admission, compatibility,
enable/disable, lazy resolution, failure states, and bounded execution are
independent of each capability implementation. This is a cooperative extension
boundary, **not a sandbox or an in-process thread terminator**.

| Capability | Adapter / implementation | Policy |
|---|---|---|
| Reasoning | `reasoning_adapters.py` / existing `ada.py` provider helpers | Groq quota chain, or explicitly selected local Ollama; no automatic cross-provider fallback. |
| Memory | `memory_sqlite.py` / `memory.py` | Relevant bounded recall; atomic save/delete batches and actual committed results. |
| STT / TTS | `voice_adapters.py` / `stt_worker.py`, `voice.py` | Independent lazy lifetimes: supervised microphone/Whisper subprocess; separate speech-output engine. |
| Navigation | `browser_navigation_adapter.py` / isolated browser worker | Explicit URL/task only; output never enters memory, chat history, or TTS. |
| `CapabilityKind.AGENT` | `CodingAgentPort` / `OpenCodeAgentAdapter` | Non-idempotent tasks, scoped to the local project allowlist. Never retry a prompt automatically. |

### Local coding projects

Run `python ada_projects.py add <path> [--alias <alias>]`, `list`, or `remove <alias|id>`
on the ADA host with the same user account and data directory as ADA.
The allowlist uses `%LOCALAPPDATA%/ada/projects.db` on Windows and
`$XDG_DATA_HOME/ada/projects.db` on POSIX. Unset or nonlocal/relative values
fall back to `~/AppData/Local` or `~/.local/share` as the data directory, and
a default database path inside any Git repository is rejected.
The allowlist never trusts `ada_state.db` from the working directory by default.
`ProjectRegistryPort` accepts only exact canonical Git roots, not a parent
repository, a bare repository, a home or drive root, or a mismatched worktree
(`core.worktree` or `GIT_WORK_TREE`/`GIT_DIR`/`GIT_COMMON_DIR`).
`gitdir` backlinks must target the project's `.git` marker and are required for linked worktrees.
Only active Git configuration is evaluated (`config`, active `include`/`includeIf`,
and `config.worktree` when `extensions.worktreeConfig` is enabled, regardless of format).
`GIT_CONFIG_COUNT` and then `GIT_CONFIG_PARAMETERS` override runtime settings (last wins),
not repository discovery. Malformed environment configuration is rejected.
Removal and prompt admission are serialized per project inside the ADA process
without creating sidecar lock files. Removing a record blocks new admissions
without deleting the repository or stopping an admitted task; a separate CLI
process does not lock an in-flight HTTP prompt request.

With `OPENCODE_SERVER_PASSWORD` configured, `/estado` lists `agent.opencode`.
Its probe checks configuration, not server reachability. Start OpenCode 2.4.2
separately with `opencode serve --hostname 127.0.0.1 --port 4096` and the same
password. ADA uses Basic Auth (`opencode`) and accepts a custom loopback origin
via `OPENCODE_SERVER_URL`. It does not start OpenCode or follow redirects.

Before submitting a prompt, the adapter checks the project's alias, ID, and root
and verifies the session belongs to that project; for reused sessions it re-checks
idleness after subscribing to `/api/event`. OpenCode 2.4.2 execution events carry
`sessionID` only, so reused sessions must not be shared with concurrent external
clients; the adapter requires an observed start and matching `inboxID` before
attributing execution events and interrupts/fails closed on overlap or ambiguity.
V2 tool and execution events drive
live logs and terminal events; session diffs supply changed files and patches.
Only explicit replies to a pending request are sent (`approve` → `once`,
`reject` → `reject`). Cancel closes the stream and requests session interruption.
The allowlist is not a filesystem sandbox; OpenCode still enforces its own
tool permissions. No project or agent HTTP routes are added here.

### Headless composition

Hosts without a terminal call `create_session(headless=True)` and render the
results of `session.handle_text(...)` themselves. The facade suppresses Rich
status and progress output and disables the registry's speech-output extensions,
including `tts.edge_with_local_fallback`. Use a dedicated registry when
injecting one: these extensions are disabled on the supplied registry itself.
The default CLI keeps its existing output and audio behavior.

Provide `navigation_notice` to deliver the disclosure before page content falls
back from local to cloud reasoning. Without a notice sink, that transition is
skipped. Direct facade callers can replace terminal rendering with plain-text
`on_status` and `on_event` callbacks for memory, or `on_notice` for model rotation.
The base prompt is loaded from `system_prompt.txt` next to `ada.py`, regardless
of the host's working directory.

### Memory and facade compatibility

`MemoryPort` retains its existing recall/single-item contract.
`MemoryCommandPort` is an additional structural protocol for complete ordered
listing and atomic batches; it does not overload filtered recall as a full key
catalogue. The SQLite adapter reuses `memory.save_memories()` and
`memory.delete_memories()` so batch validation, rollback, upsert order, and
actual-deletion acknowledgements remain unchanged. A replacement supporting only
`MemoryPort` can still provide chat context; memory commands report the missing
contract instead of writing directly to SQLite.

SQLite connections set `busy_timeout=5000` and attempt to enable WAL. If an
existing read-only rollback database rejects the switch with `SQLITE_READONLY`,
it remains readable with the same timeout. WAL may create `-wal` and `-shm`
files alongside writable databases.

The public `get_client`, `get_system_prompt`, `execute_memory_command`,
`run_browser_task`, `VoiceEngine`, and `chat_loop` facades remain available.
Command extraction and persistence are injected through registry-backed
callbacks; pure formatting/validation reuse the existing helpers. Browser and
speech-output runner references are resolved from the facade at use time,
preserving test injection. STT tests inject a worker command rather than a
parent-side voice engine. Direct CLI execution binds the same facade module used by the
reasoning adapters.

### Conversation sessions

`SessionManager` takes a session factory (for example, a callable wrapping
`create_session(headless=True)`) and an optional `ConversationStorePort`.
It serializes turns per session ID without blocking turns in other sessions.
The existing CLI does not use the manager.

| Mode | History | `salir` |
|---|---|---|
| `ephemeral` | In RAM, scoped to the manager. | Removes the session and calls its orchestrator's `shutdown()`. |
| `persistent` | Ordered snapshots in `SqliteConversationStore` (`ada_state.db`, separate from `ada_memory.db`). | Drops only the cached orchestrator; the next turn reloads the same history. |

Snapshots include the system message and are replaced atomically only when a
successful turn changes history. Deleting a persistent session also deletes
its messages. `shutdown_all()` drains admitted operations before releasing
cached sessions without deleting saved history. Callbacks can observe state but
must not start another session operation on the same manager. Use one manager
to serialize turns against a given store.

### Diagnostics and fault isolation

Core diagnostics redact configured `GROQ_API_KEY`, `OPENAI_API_KEY`, `ADA_TOKEN`,
and `OPENCODE_SERVER_PASSWORD` values, as well as known token patterns. Hosts
can opt in to `ada_adapters.file_logging.configure_redacted_file_logger(path)`
for rotating UTF-8 logs (5 MB per file, up to three backups by default). The
logger redacts formatted messages and exception text, including common Python
and JSON escapes, and does not propagate records to other loggers. The caller
owns the file handler's lifetime.
Do not send arbitrary provider payloads or credentials to logs.

`/estado` reports every registered extension's ID, installed/enabled/compatible/
available status, registry state, active selection, configured model, and reason.
The default composition includes both reasoning manifests and disables the
unselected one. Local probes do not call providers, initialize audio hardware,
launch a browser, or access SQLite. `READY` is local readiness only, not a remote
health or credential check; the last confirmed model comes from a successful
completion. Incompatible/disabled/failed entries are not revived by diagnostics.

`/navegar` is intercepted before memory commands and normal chat. The existing
pure URL guard runs before optional worker preparation, and execution crosses
`registry.execute(CapabilityKind.NAVIGATION, ...)`. Failures leave history and
memory unchanged. STT and TTS errors are independent of reasoning and memory.

For chat, selected memory is read through the registry; if unavailable, a visible
notice accompanies the memory-free response. A provider failure instead returns
an honest limited-mode error and does not commit the attempted turn. Extraction
failure never invokes a memory mutation. Invalid extracted records are rejected
before calling the storage extension, so SQLite execution failures remain
distinguishable from input errors. Empty/truncated
chat responses get one retry; writes/deletes are never replayed. The next user
turn that uses a failed capability can recover its extension. `enable()`
refuses recovery while a timed-out invocation is still running. Registry
deadlines bound waiting, not SDK thread termination.
Interactive STT uses `InteractiveSpeechInputPort` alongside the unchanged
`SpeechInputPort.transcribe(audio: bytes) -> str`. The orchestrator routes
start/poll/stop through short `registry.execute` calls; user-duration waiting is
never inside a registry invocation. The host's single `TerminalInput` polls
worker health and terminal readiness on the calling thread, without abandoned
stdin-reader threads. A worker failure returns immediately to written chat.
Subsequent microphone requests explicitly retry the quiescent registry entry;
the adapter refuses a replacement when termination remains unconfirmed.

Tests injecting `ada.run_browser_task` also double the browser adapter's
readiness probe (or supply a registry with their own navigation extension).
Replacing only execution must not bypass production dependency checks.

`tests/test_architectural_resilience.py` exercises missing optional extensions,
navigation and voice failures, reasoning outages, safe memory-command aborts,
diagnostics, Groq model fallback, explicit local selection, and SQLite atomicity
using doubles and temporary databases. It makes no live provider requests.

## Flujo de datos y servicios externos

Chat and voice-output selection are independent. `get_client()` defaults to Groq
using `GROQ_API_KEY` and its OpenAI-compatible endpoint; it does not choose local
chat based on `OPENAI_API_KEY`. `chat_loop()` constructs the session registry;
STT starts its persistent worker only when requested; TTS creates its independent
`VoiceEngine(mode="edge")` only when speech output is requested.
Speech output remains disabled unless `--speak` is set; audio failures leave text
chat available.

### Provider configuration

Install core dependencies with `pip install -r requirements.txt`, set
`GROQ_API_KEY` in the launching environment, and run `python ada.py`.
`DEFAULT_GROQ_MODELS` defines `openai/gpt-oss-20b` → `openai/gpt-oss-120b`;
comma-separated `ADA_GROQ_MODELS` overrides the ordered chain.
`create_chat_completion_with_fallback()` rotates only on HTTP 429. It rebuilds
request parameters with `_build_completion_kwargs()` for each candidate: Groq
reasoning models receive low/medium reasoning effort and suppress reasoning
output, rather than receiving Ollama's `options` payload. Other failures do not
trigger a provider switch. The interactive SDK timeout is 25 seconds with zero
SDK retries; evaluation deadlines below are separate.

For local chat, run `ollama run qwen2.5:3b` and `python ada.py --provider local`.
`ADA_LOCAL_MODEL` changes that chat model without affecting the browser model.
No Groq key is required in local mode.

| Ruta | Datos y destino |
|---|---|
| Transcripción (`stt_worker.py`, `MicrophoneCapture`) | Whisper recibe el audio del micrófono como una matriz NumPy en la memoria del proceso aislado. No se envía la grabación a un servicio de transcripción. El texto resultante se procesa como una entrada escrita. |
| Conversación (`ada.py`, `get_system_prompt` y `chat_loop`) | Groq by default, or Ollama with `--provider local`, receives the current message, recent history and system prompt. `memory.select_memories_for_prompt()` selects records locally; default cloud chat sends those selected values to Groq. Quota fallback resends the context to another Groq model. |
| Guardado (`ada.py`, `execute_memory_command`) | El proveedor seleccionado recibe la orden y su contenido para extraer los datos. SQLite guarda el resultado localmente. La solicitud de extracción no incluye el conjunto de recuerdos existentes. |
| Borrado (`ada.py`, `execute_memory_command`) | Si hay recuerdos, el proveedor seleccionado recibe la orden y la lista de claves existentes para identificar cuáles borrar. Esta solicitud no incluye sus valores. SQLite ejecuta el borrado localmente; si no hay recuerdos, no se solicita selección al modelo. |
| Historial de comandos (`ada.py`, `chat_loop`) | La orden de memoria y su confirmación se añaden al historial reciente y pueden enviarse en una conversación cloud posterior. Tras el comando se recargan las instrucciones base; la selección de recuerdos se calcula con el siguiente mensaje conversacional. |
| Síntesis opcional (`voice.py`, `_speak_edge`) | Con `--speak`, Edge TTS recibe fragmentos del texto de respuesta, después de la limpieza para lectura. Ese texto puede contener datos personales o recuerdos mencionados por ADA, aunque el proveedor del chat sea local. Sin esa opción no se solicita síntesis. |
| `/navegar` (`browser_navigation.py`, `browser_worker.py`) | Local Edge accesses the requested site. A separate local Ollama model receives only the explicit task and page data, not ADA memories or chat history. Groq credentials are not passed to this worker. |

La ubicación local de `ada_memory.db` no garantiza que los datos guardados permanezcan exclusivamente en el equipo. Eliminar un recuerdo de SQLite tampoco retira copias de información ya enviada a servicios externos. Estas rutas describen el procesamiento de conversaciones, no las descargas de instalación o de modelos.

### Selección acotada de recuerdos

Solo se mantienen en caché las instrucciones base. En cada turno se comparan palabras del mensaje actual con categoría, clave y valor, normalizando mayúsculas y tildes, separando guiones bajos y descartando palabras funcionales comunes. Se ordena por cantidad de coincidencias distintas; los empates usan `updated_at` e `id` descendentes.

El bloque completo incluye hasta cinco registros y 1.200 caracteres Unicode, contando encabezado y formato. Los registros que no caben se omiten completos y se prueban los siguientes; no se modifica SQLite. Sin coincidencias o espacio, se indica ausencia de recuerdos pertinentes para ese turno. El límite es aproximado respecto a tokens, sin tokenizadores ni dependencias nuevas; no garantiza 300 tokens ni limita toda la solicitud. No hay búsqueda semántica, catálogo de sinónimos ni controles nuevos de exclusión cloud. El historial puede conservar datos mencionados antes.

## Navegación opcional

### Local Browser Use worker

`/navegar <https-url> <task>` is intercepted before memory commands and chat.
`browser_navigation.py` uses only the standard library and starts
`browser_worker.py` with the interpreter from `.venv-browser`. Browser Use's
dependencies never need to be imported into ADA's core environment. The JSON
request contains only the URL and explicit task; external results are rendered
as plain data, not executed or added to memory, chat history or online speech.

The worker explicitly selects local Edge and a loopback Ollama model through
`ADA_BROWSER_MODEL` (default `qwen2.5:3b`), independently of Groq chat or
`ADA_LOCAL_MODEL`. Its `.venv-browser` environment remains separate. It does
not inherit provider credentials, load `.env`, enable Browser Use cloud sync or
use its default hosted model. A dedicated profile and temporary job directory
separate browser state from personal profiles and the repository. Browser Use
anonymous telemetry and automatic extensions/downloads are disabled.

The positive action set contains only `open_page`, `read_page`, and `done`.
Navigation is limited to the supplied public HTTPS host, with step/time bounds
and parent-owned process-tree cancellation. On `Ctrl+C`, the registry stops
the owned tree and reaps the browser worker before forwarding the interrupt.
In-process calls without a cancellation hook stay busy until they return.
No generic shell, file, upload,
click, form-input or arbitrary-evaluation tool is exposed to the model. Trusted
adapter code reads page text through CDP. These controls are not a complete
network or operating-system sandbox; page scripts and subresources remain a
separate risk. Runtime checks must establish local model/browser compatibility,
not infer it from package installation or mocked tests.

### HTTP jobs and SSE

The authenticated HTTP chat route validates navigation arguments and the URL
before returning `202` with `kind: "job"`, `job_id`, and `job_kind: "navigation"`.
Invalid input stays a synchronous `200` chat error. A process-local `JobManager`
has one heavy slot; a concurrent submission receives `409` with `detail.job_id`.

- `GET /jobs/{id}` returns the state, result, and redacted error.
- `GET /jobs/{id}/events` replays up to 500 retained events strictly after
  `Last-Event-ID`, then tails the job. Frames contain `id`, `event`, and JSON
  `data`; idle streams send `: ping` every 15 seconds. Streams close after the
  terminal event. After a replay gap, use the snapshot to recover current state.
- `POST /jobs/{id}/cancel` is idempotent. `cancel_requested` acknowledges the
  signal; `cancelled` follows after the runner stops. The registry interrupts
  owned browser resources and does not start fallback work after cancellation.
  The slot stays held during cleanup. The bundled server cancels jobs while
  draining open streams and joins them before closing sessions. Jobs and
  events are not persisted across restarts.

## Synthetic provider evaluations

`tests/test_memory_prompt.py` and `tests/test_memory_retrieval.py` stay offline
unless `ADA_RUN_MODEL_EVALS=1`. `ADA_EVAL_PROVIDER` defaults to `groq`; `local`
selects Ollama. Both reuse the production client, completion options and quota
fallback. `IsolatedPromptFixture` supplies temporary SQLite databases and synthetic
records only; the real `ada_memory.db` is never read or transmitted.

The SDK uses `timeout=15, max_retries=0`. Each completion runs in a subprocess
with a 15-second wall-clock deadline, bounding the whole fallback chain as well
as stalled I/O. The enclosing authenticated suite is limited to 60 seconds and
uses fail-fast without automatic paid reruns; HTTP 401 prevents further requests.
The worker imports ADA/SDK types before the fixture's temporary module patch to
avoid duplicate SDK classes. An offline real-SDK/MockTransport regression covers
response parsing; mocked HTTP 429 covers fallback without spending real quota.

On 2026-11-09 the authenticated suite passed 101 tests in 35.128 s (37.469 s
including process startup), with six synthetic cases/seven completion calls using 20b as primary and
four optional browser checks skipped. Separate stateless streaming probes used
`time.perf_counter()` and a short Spanish prompt:

| Model | First visible content | Visible tokens/s after TTFT | Total |
|---|---:|---:|---:|
| `openai/gpt-oss-20b` | 1.278 s | 904.6 | 1.312 s |
| `openai/gpt-oss-120b` | 1.365 s | 669.9 | 1.407 s |

Throughput excludes the six reported reasoning tokens per response and divides
31/28 visible tokens by `(total - TTFT)`. TTFT excludes reasoning-only and blank
chunks. These are single short, potentially buffered samples, not sustained
generation-speed guarantees. See [the evaluation commands and measurement
details](README.md#measured-groq-evaluation-and-latency-2026-11-09).

## Ciclo de Vida del Comando de Voz (Push-To-Talk)

1. Empty `ENTER` requests STT through the registry. The supervisor assigns a fresh `job_id`, starts `stt_worker.py` lazily and assigns the process to a kill-on-close Windows Job Object before sending its first command (POSIX: a new process session).
2. Worker stdin/stdout carry bounded JSON lines only: `start`, `initializing`, `recording`, `stop`, `transcribing`, `result`, structured `error`, and `shutdown`. Every message carries its job identity; stale identities, malformed messages and unexpected EOF fail closed. Third-party stdout is redirected away from IPC.
3. The worker imports PyAudio/NumPy/Whisper, caches `WhisperModel("base", device="cpu", compute_type="int8")`, opens the microphone, and collects PCM through its callback. The parent owns all terminal reads and monitors worker health without a blocking recording `input()` or background stdin thread.
4. Initialization has a 30-second deadline. Active user recording has no deadline. The second `ENTER` starts a separate 5-second stop/cleanup deadline; `transcribing` starts a 30-second inference deadline. Adapter constructors allow shorter deadlines in deterministic tests.
5. Cleanup and inference stay in the worker. PCM is normalized to Float32 in RAM, with no recording files. Successful silence is an empty input result, not `EMPTY_RESPONSE`; it neither invokes reasoning nor degrades STT.
6. Device, cleanup, dependency, IPC and transcription failures update STT diagnostics independently of chat/memory. Cancellation invalidates the job before bounded process-tree termination and reaping. A confirmed exit permits an explicit later microphone retry; an unconfirmed exit permanently quarantines that adapter's microphone use, with an explicit `FAILED` reason. It does not prevent written chat or claim OS-driver repair.
7. Successful captures retain the process/model across turns. Exit/EOF/`Ctrl+C` closes the owned worker tree; a failed or interrupted capture never enters history or mutates SQLite.

La carga de Whisper se traslada al primer uso del micrófono. En Windows con Python 3.13.7, la mediana desde el lanzamiento del proceso hasta el primer prompt escrito pasó de **3,86 s a 1,94 s** frente al commit `353fa4b`: **1,92 s menos (49,8 %)**. Se descartó un calentamiento y se midieron cinco procesos nuevos por versión, alternando el orden, con dependencias y modelo en caché y descargas desactivadas. No mide el primer uso del micrófono, una caché fría ni el tiempo de respuesta; no garantiza el mismo resultado en otros equipos. Las tres evaluaciones locales de memoria con `qwen2.5:3b` también pasaron usando datos sintéticos; véanse los controles y las limitaciones en [README.md](README.md#measured-text-startup).

---

## Recuperación de la salida de voz

`speak()` devuelve un `SpeechResult` con éxito o fallo, motor, cantidad de fragmentos cuya reproducción terminó y, si corresponde, etapa y error. La generación de Edge usa un `AudioResult`: terminar sin excepción no basta si el archivo falta o está vacío.

La reproducción mantiene la precarga del siguiente fragmento. Si falla la generación, se termina de reproducir el fragmento actual antes de usar `pyttsx3` para el texto pendiente. Si falla la reproducción, el motor local reinicia únicamente el fragmento interrumpido y los siguientes; los fragmentos completados no se repiten. No hay recuperación exacta por palabra.

Antes del respaldo se resuelve la precarga pendiente y se intenta liberar la reproducción y eliminar los archivos temporales. Un error de limpieza se informa sin convertir una reproducción completada en un motivo para repetirla. Las cancelaciones no activan el respaldo. Si ambos motores fallan, se avisa y se conserva la respuesta escrita; el chat puede continuar. No se implementa una máquina de estados ni se alteran los controles de `--speak` o del micrófono.

## Decisiones de Diseño y Caminos Descartados (ADRs)

Para evitar regresiones, se documentan rigurosamente los enfoques arquitectónicos que se probaron y fueron descartados:

### 1. Extracción de Memoria: Tool Calling vs. Híbrido
- ❌ **Descartado (Tool Calling Nativo):** Obligaba a hacer dos llamadas completas al LLM por turno. Modelos pequeños (como el 3B) alucinaban los formatos JSON o entraban en bucles. Esto duplicaba la latencia percibida.
- ✅ **Decisión (Actual):** Enrutamiento híbrido. Expresiones regulares interceptan intenciones duras al inicio de la frase (`"Anota..."`, `"Borra..."`). Si hay match, el LLM actúa puramente como un parser JSON veloz. La latencia general se reduce a la mitad.

### 2. Terminal ownership (push-to-talk)
- **Rejected:** an indefinitely blocking recording `input()` or an abandoned background input thread; either prevents safe return to text after worker failure.
- **Current:** one parent-owned controller. Windows console polling imports `msvcrt` only on Windows; POSIX uses `select`, and redirected Windows pipes use readiness inspection. Injected `builtins.input` remains supported for tests. Audio capture never reads the terminal.

### 3. I/O de Archivos de Audio para Whisper
- ❌ **Descartado (Archivos Temporales `.wav`):** Python 3.13 modificó el manejo de descriptores, y Windows bloquea agresivamente archivos abiertos (`NamedTemporaryFile`). Lanzaba `PermissionError` o `metadata_errors` cuando Whisper intentaba acceder a un archivo que Python aún tenía "tomado". Además, reducía la vida útil del disco (SSD) por I/O constante.
- ✅ **Decisión (Actual):** Procesamiento directo en RAM. Convertimos los frames crudos PCM a un `numpy.ndarray` in-memory. Whisper lo consume directamente. Cero bloqueos, máxima velocidad.

### 4. Interfaz Gráfica (CLI) y Adaptabilidad
- ❌ **Descartado (Anclaje a la izquierda y Ancho fijo):** Aunque fijar un límite duro (ej. `width=100`) y anclar el diseño a la izquierda previene que los bordes ASCII se rompan al redimensionar la ventana, arruinaba la estética fluida, simétrica y centrada que busca el proyecto.
- ✅ **Decisión (Actual):** Mantener el renderizado fluido adaptado al ancho total y el logo centrado dinámicamente (`Align.center`). Se acepta la limitación técnica inherente de las terminales estándar (TTY), en las cuales achicar agresivamente la ventana *después* del renderizado empuja los caracteres físicos y descuadra los bordes. Se establece que para solucionar esto definitivamente en el futuro sin sacrificar estética, se debe migrar de un script CLI a un framework completo de TUI (como `Textual`).
