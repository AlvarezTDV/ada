<p align="center">
  <img src="assets/brand/ada-banner.gif" alt="A.D.A Animated Banner" width="100%">
</p>

# A.D.A. (Advanced Desktop Assistant)

A.D.A is a personal conversational assistant designed to run on your computer. It combines local speech recognition, low-latency responses, and persistent long-term memory.

## 🌟 Features

- 🎙️ **Local Push-to-Talk:** Transcribe speech locally with `faster-whisper`, without sending microphone recordings to a cloud transcription service.
- 🧠 **Persistent Memory:** Remember personal information and preferences in a local SQLite database (`ada_memory.db`).
- 💬 **Minimal Terminal Interface:** A clean `Rich` interface with ANSI screen updates to reduce console clutter.
- ⚡ **Reduced Latency:** Hybrid command routing and concurrent text-to-speech (TTS) generation prepare audio while the assistant is speaking.
- 🧩 **Replaceable Extensions:** A hexagonal core and microkernel registry isolate reasoning, memory, speech, and navigation. `/estado` reports live local extension diagnostics and the last confirmed chat model.

ADA starts in text mode without loading audio dependencies or opening audio devices. **Conversational chat uses Groq by default**, with `openai/gpt-oss-20b` and automatic quota fallback to `openai/gpt-oss-120b`. Speech recognition runs locally; `--provider local` also keeps chat on Ollama. Optional Edge TTS speech synthesis uses an online service and sends the text to be spoken.

## Privacy and Data Transfers

**Local chat does not make enabled speech output offline.** Speech output is off by default. With `--speak`, Edge TTS is the default synthesis engine and sends response text to an online speech service, independently of the chat provider.

| Operation | Where it runs | Data sent to an external service |
|---|---|---|
| Microphone transcription | Local Whisper | No microphone recording is sent to a cloud transcription service. The resulting text follows the chat or memory-command route below. |
| Chat through local Ollama (`--provider local`) | Your computer | No conversation data is sent to a cloud chat provider. With `--speak`, Edge TTS receives the spoken response text. |
| Default cloud chat | Groq (`https://api.groq.com/openai/v1`, using the OpenAI-compatible SDK) | Your current message, recent conversation history, and the system prompt, which includes only the memory entries selected for this turn. Quota fallback resends that context to another model on Groq. |
| Optional `/navegar` | Local Edge and Ollama in `.venv-browser` | The requested site receives browser traffic. The separate local model receives the explicit task and page data, not chat history or ADA memories. |
| Save a memory in cloud mode | Cloud chat provider for extraction; SQLite locally for storage | Your save command and the information it contains. |
| Delete a memory in cloud mode | Cloud chat provider for key selection; SQLite locally for deletion | Your delete command and the names of existing memory keys, not their stored values in this parsing request. No parsing request is made when memory is empty. |
| Optional voice output through Edge TTS (`--speak`) | Online speech service | Response text after speech cleanup, which can contain personal information or recalled memories. |

Default chat requires `GROQ_API_KEY`; a missing key leaves the session in an honest limited mode rather than silently switching providers. `OPENAI_API_KEY` is not used for this default. Memory-command extraction uses the selected chat provider too. Command text and confirmed results also enter the recent conversation history and can be included in later cloud chat requests.

The SQLite database (`ada_memory.db`) is stored locally, but that does not mean its contents always stay on the device: selected memory entries are included in cloud chat context, and information repeated in a response can be sent to Edge TTS. Selection does not remove facts already mentioned in conversation history or provide per-record cloud permissions. Deleting a local memory does not retract information already sent to an external service. This section describes conversation data flows, not installation or model downloads.

See [the architecture's data-flow details](ARCHITECTURE.md#flujo-de-datos-y-servicios-externos) for the implementation paths.

## ⚙️ Requirements

- Python 3.10 or later for core features. Optional browser automation requires
  Python 3.11 or later, but below Python 4.
- A Groq API key for default chat, or [Ollama](https://ollama.com/) for explicit local chat. Optional browser automation always requires local Ollama independently of chat.
- Windows, Linux, or macOS.

## 🚀 Installation

1. Clone this repository and open the project directory.
2. Install the required AI, audio, and terminal-interface dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Set `GROQ_API_KEY` in the environment used to launch ADA. For example, in PowerShell:
   ```powershell
   $env:GROQ_API_KEY = "<your-groq-api-key>"
   ```
   Do not commit keys or print them in diagnostics. For local chat instead, run
   `ollama run qwen2.5:3b`, then start ADA with `--provider local`; no Groq key is needed.

### HTTP 403 During Speech Generation

If Edge TTS returns `403, message='Invalid response status'`, update the dependency in the same Python environment that runs ADA, then restart the assistant:

```bash
python -m pip install --upgrade "edge-tts>=7.3.1"
```

The minimum required version includes the Sec-MS-GEC v2 protocol and a server-date parsing fix. Updating addresses that incompatibility; it does not guarantee that every HTTP 403 error will be resolved. See the [7.3.0 and 7.3.1 release notes](https://github.com/rany2/edge-tts/releases).

## 🎮 Usage

Start A.D.A by running the main script:

```bash
python ada.py
```

The default chain is `openai/gpt-oss-20b` → `openai/gpt-oss-120b`.
Only HTTP 429 (quota/rate limit) rotates to the next model; authentication,
permission, timeout and other failures do not silently change providers.
Override the ordered chain with comma-separated `ADA_GROQ_MODELS`, for example:

```powershell
$env:ADA_GROQ_MODELS = "openai/gpt-oss-20b,openai/gpt-oss-120b"
```

To use local Ollama instead:

```bash
ollama run qwen2.5:3b
python ada.py --provider local
```

`ADA_LOCAL_MODEL` overrides the local chat model. `/navegar` does **not** use
the chat provider or its fallback chain: its separate local model is selected
by `ADA_BROWSER_MODEL`, and its dependencies stay in `.venv-browser`.

The default conversational prompt and explicit memory commands are in Spanish. To enable spoken responses independently of microphone input:

```bash
python ada.py --speak
```

Run `python ada.py --help` for the available startup options. Audio dependencies in `requirements.txt` are needed only when using their respective audio features; missing or failing audio components report an error without preventing text chat.

### Local HTTP API

Set `ADA_TOKEN` to a random secret of at least 16 characters (32+ recommended).
Run `python -B -m ada_server.app`. Uvicorn listens only on `127.0.0.1:8000`.
`GET /health` is public; it returns `{"status":"ok"}` without diagnostics.
The installable Android PWA is served at `/` on the same origin. For mobile
data access, follow the [private Tailscale Serve setup](docs/MOBILE_TAILSCALE_SETUP.md).

- **Native clients:** Send `Authorization: Bearer <ADA_TOKEN>`. Never put the token in a URL.
- **Direct loopback browser clients:** Set `ADA_TLS_CERTFILE` and `ADA_TLS_KEYFILE` to enable HTTPS
  with a trusted certificate for `127.0.0.1`. From the same origin, send
  `POST /auth/login` with `{"token":"<ADA_TOKEN>"}` to receive a signed
  `HttpOnly`, `Secure`, `SameSite=Strict` cookie. It expires after seven days.
  `GET /auth/me` checks authentication; `POST /auth/logout` clears the browser cookie.
  Rotate `ADA_TOKEN` and restart to invalidate issued cookies and the old Bearer token.
- **Sessions:** `POST /sessions` defaults to `ephemeral`; use `{"mode":"persistent"}`
  to retain history in `ada_state.db`. Use `GET /sessions` to list sessions,
  `POST /sessions/{id}/chat` with `{"text":"..."}` to chat, and
  `DELETE /sessions/{id}` to delete one. `GET /status` returns redacted diagnostics.

### Windows startup without sign-in

Follow the [Windows background setup](docs/WINDOWS_BACKGROUND_SETUP.md) to run ADA
at boot under a dedicated standard account with NTFS-protected secrets, rotating
logs, and restart on failure. The background entrypoint still binds only to loopback.

### Interaction Controls
- **Text:** Type next to the `🔴 > ` prompt and press `ENTER`.
- **Diagnostics:** Type `/estado` to inspect registered extensions, their enabled/compatible/available status, failure reasons, and the last confirmed model.
- **Exit:** Type `salir`, `exit`, or `quit`; these commands and `/estado` work without a reasoning provider.
- **Microphone:** Leave the input empty and press `ENTER`. A supervised local worker loads Whisper (`base`, CPU/int8); the model may need downloading if it is not cached. When "Grabando..." ("Recording...") appears, speak, then **press ENTER again** to stop recording. The transcription is submitted automatically. Later successful microphone uses reuse the same worker/model. Silence returns to the prompt without reasoning or marking STT unhealthy.
- **Spoken responses:** Disabled by default; opt in with `--speak`. Playback initializes on the first response, separately from Whisper. Edge TTS falls back to local synthesis if it fails; if both fail, the written response remains available.

### Extensions and limited mode

`ada.py` builds an `ExtensionRegistry` and delegates turns to
`ada_core.orchestrator.SessionOrchestrator`. The dependency-free `ada_core`
defines ports and routing policy; `ada_adapters` bridges them to the existing
Groq/Ollama clients, SQLite, voice engine, and isolated browser worker.

The default registry lists `reasoning.groq`, `reasoning.ollama_local`,
`memory.sqlite`, `stt.faster_whisper`, `tts.edge_with_local_fallback`, and
`navigation.browser_use_edge`. The unselected reasoning provider is `DISABLED`;
there is no automatic switch from Groq to Ollama.

`/estado` shows `READY`, `DISABLED`, `UNAVAILABLE_DEPENDENCY`, `DEGRADED`, or
`FAILED`, plus rejected incompatible entries when present. It resolves lazy
local probes without generating a response, opening audio devices, launching a
browser, or modifying memory/history. `READY` is **local readiness, not proof of
working credentials, network, quota, or an installed remote model**. The active
model is confirmed only by a successful reasoning response.

Browser, microphone, or speech-output failures report their limitation without
preventing subsequent written chat. A memory-extension failure allows chat with
an explicit notice that stored memories are unavailable. A reasoning outage,
invalid key, or exhausted model chain produces no fabricated answer or memory
success: failed turns do not enter history, and failed extraction never writes
or deletes memory. Invalid extracted values do not disable memory. `/estado`
reports failures without resetting them. A new turn that uses a failed extension
tries it again only after its previous call has finished. Memory mutations are
never replayed automatically; empty/truncated chat output gets one bounded retry.
Registry timeouts bound waiting, not termination of in-process extension code.
Interactive microphone input instead uses short registry operations and a
supervised subprocess. Startup/model loading is bounded to 30 seconds, stop/audio
cleanup to 5 seconds, and transcription to 30 seconds. **Active recording has no
30-second deadline**: the second `ENTER` stops it. The parent alone reads the
terminal, polling worker health while waiting for that key; a worker failure
does not require another `ENTER` before text chat resumes.

On a timeout or failure, ADA stops and reaps the worker (bounded shutdown),
reports the limitation, and leaves history/SQLite unchanged. A new empty
`ENTER` explicitly retries microphone input only after the previous process is
confirmed dead. If termination cannot be confirmed, `/estado` shows `FAILED`
with a quarantine reason and text chat, diagnostics and exit remain available.
This isolation cannot repair a malfunctioning OS audio driver. `Ctrl+C` exits
the session and closes the owned worker/process tree. No recording files are
created; PCM stays in worker memory.

### Optional local browser automation

ADA uses the **Browser Use Python library**, installed separately from its core
environment, with **local Microsoft Edge and Ollama**. No hosted browser, paid
model API, or Browser Use account is required. Website access still uses the
Internet. Other ADA features retain their own documented network behavior.

Prepare the isolated environment on Windows using Python 3.11 or later, but below
Python 4. The `python` command below must refer to that interpreter:

```powershell
python -m venv .venv-browser
.\.venv-browser\Scripts\python.exe -m pip install -r requirements-browser.txt
```

Edge must already be installed in its standard Program Files location. Start
Ollama with an already-installed compatible model; the browser model defaults
to `qwen2.5:3b`. It is never downloaded automatically. To select another installed
model explicitly, set `ADA_BROWSER_MODEL` before starting ADA. Model availability
does not guarantee reliable browser reasoning. A `modelo local` task failure
means the agent did not establish a successful answer; it is not displayed as
success. Change models only deliberately, never through an automatic cloud or
model-download fallback.

Start `python ada.py`, then use an explicit URL and a reading task:

```text
/navegar https://example.com Report the page title and purpose.
```

This initial capability reads public HTTPS pages on the supplied host. It does
not log in, fill forms, click buttons, upload/download files, execute model-supplied
JavaScript, or modify your computer. The model can only open an authorized page,
read its text, and finish. It sees the explicit task and page data, not ADA's
system prompt, memories, credentials or chat history. Its generated answer is
display-only and is not sent to chat history, memory or online speech.
Page observations include the actual URL, title, language and bounded text;
foreign-origin observations are rejected. The final answer is model-generated,
not a verbatim quotation or a guarantee of factual accuracy. Check important
claims against the source, especially with smaller local models.

The worker uses an isolated local process, headless Edge, and a disposable
profile in its temporary job directory outside the repository. It does not
reuse personal profiles or retain logins. Windows identity paths are preserved
for Edge startup, while Browser Use configuration and agent files stay in the
job directory. Anonymous Browser Use telemetry, cloud
sync, default extensions and downloads are disabled; inherited API keys and
proxy variables are not passed to the worker. The browser task never switches
to a hosted model, even if ADA's regular chat uses one.

Tasks have a six-step cap and a 180-second parent-process limit. Ctrl+C cancels
the task and stops its owned process tree. Failures are not automatically retried
or reported as successful answers. Ordinary text chat still works without the
optional environment. Code acceptance covers command routing, isolated SDK
configuration, URL/action guards, failure handling and process cleanup. Model
answer quality is a separate manual check: an agent's successful completion
does not independently verify its claims. Keep reviewing answers against the source.

These are application-level controls, **not an OS sandbox or network firewall**.
Top-level destination and agent-action restrictions do not isolate every page
script or subresource request. Do not use a personal authenticated profile for
untrusted tasks. Browser Use and Edge updates can affect compatibility.

Run core regression tests with `python scripts/run_tests.py`.
Optional library checks use the isolated interpreter and `test_browser_worker.py`;
real Edge/Ollama evaluation is opt-in and uses only public test content.

Voice fallback tracks completed fragments: if Edge generation or playback fails, local synthesis continues from the first unfinished fragment instead of repeating the whole response. A fragment interrupted during playback restarts from its beginning, so a few words may repeat; exact word-level recovery is not guaranteed. Empty or missing generated audio also triggers fallback. If both engines fail, ADA reports the problem and keeps text chat available.

If recording fails after it starts, press `ENTER` to finish that recording attempt and return to typing. The first microphone use now bears the Whisper loading cost instead of chat startup.

### Measured Text Startup

On Windows with Python 3.13.7, the median time from launching a fresh process to the first text prompt fell from **3.86 s to 1.94 s**, a **1.92 s (49.8%) reduction** compared with commit `353fa4b`, before optional audio.

The comparison used one discarded warmup and five measured runs per version, alternating their order. Dependencies and the Whisper model were already cached; model downloads were disabled. Both versions used isolated SQLite databases and local-chat configuration, with real imports and initialization, stopping at the first prompt before submitting a message. This is a cached-startup measurement on one machine, not a cold-cache, first-microphone, or response-latency benchmark, and it does not guarantee the same improvement elsewhere.

### Managing Memories
Use explicit commands to save or delete information. Start your message with a supported Spanish command word; the examples below retain those keywords so they work with the current command parser.

- **Save information:** Use *"Anota"*, *"Guarda"*, or *"Memoriza"*.
  - *"Anota que prefiero el té verde."* — Remember that I prefer green tea.
  - *"Por favor guarda que soy ingeniero de software."* — Please remember that I am a software engineer.
- **Delete information:** Use *"Borra"*, *"Olvida"*, or *"Elimina"*.
  - *"Borra mi edad."* — Delete my age.
  - *"Olvida mi edad."* — Forget my age.

Memory commands validate the model's JSON before applying changes. Saving requires a non-empty array of objects with non-empty string `key` and `value` fields; `category` defaults to `general` when omitted and otherwise must also be a non-empty string. Surrounding whitespace is trimmed and line breaks are replaced with spaces. Existing keys are updated as before.

Deletion accepts only an array of non-empty string keys selected from those offered to the model. An empty selection means no match. Invalid batches are rejected in full, and database failures roll back the batch. ADA confirms only committed saves or actual deletions, using the existing error/no-match responses without additional startup notices. Validation checks structure and allowed keys, not whether the model understood an ambiguous request correctly.

### Bounded Local Memory Retrieval

Each conversational turn selects memories locally before calling the chosen chat model:

- Rank by the number of distinct query words matching the category, key, or value. Matching ignores case and accents, splits underscore-separated keys, and ignores common Spanish/English function words. It does not infer synonyms or use embeddings.
- Break equal-score ties by latest update, then newest record ID. Repeated words do not increase the score.
- Include at most **five complete memories** within **1,200 Unicode characters for the entire memory block**, including its heading, guidance, labels, and footer. Skip oversized records and try the next match; never truncate or delete stored data.
- If nothing matches or fits, state that no relevant memories are available for this turn, not that the database is empty. Only base instructions are cached; selection is rebuilt from the current message.

For example, a query mentioning `bebida favorita` can retrieve a `bebida_favorita` key while omitting an unrelated programming-language record. A synonym with no shared word may miss the record; this is deliberately lexical, not semantic retrieval.

The character ceiling approximates a small context budget; **it does not guarantee 300 tokens**. It uses no model-specific tokenizer or additional dependency. It limits new memory injection, not the database size, conversation history, full request, or generated response. Save/delete parsing remains unchanged, including the existing key-list transfer in cloud deletion requests.

## Prompt tests

Run the offline regression tests without starting audio hardware or a language model:

```bash
python -B scripts/run_tests.py --timeout 45
```

The runner forces `ADA_RUN_MODEL_EVALS=0`, even if inherited as `1`. It prints
only a compact summary on success (green in an interactive terminal), and retries
the selected suite with `-v` after a failure. Both passes share one total
`--timeout` budget (45 seconds by default); a timeout kills the test process and
fails immediately. Use `--pattern "test_memory_retrieval.py"` to select a suite,
or explicitly pass `--live-evals` to enable the authenticated evaluations below.
GitHub Actions runs the offline suite on pull requests and pushes to `main`,
`feat/**`, and `fix/**`, with a five-minute job limit. Its dependencies are only
`openai`, `rich`, `pyfiglet`, and `httpx`; audio drivers are not required.

The tests use temporary SQLite databases, never your `ada_memory.db`. They check that the storage-disclosure rule has a single source in `system_prompt.txt`, memory-as-data/current-turn guidance, prompt composition, and base-instruction cache/reload behavior. The memory context does not duplicate the disclosure rule. These checks do not prove that a language model follows the instructions.

Retrieval regressions check matching, ranking, count and character ceilings, intact stored values, topic changes, and the actual chat/retry request path with any model name. Run them alone with `python -B -m unittest discover -s tests -p "test_memory_retrieval.py" -v`.

Memory-operation tests also mock model responses and cover input validation, unchanged database contents after rejected batches, transaction rollback, and confirmations based on actual results. Run them alone with `python -B -m unittest discover -s tests -p "test_memory_validation.py" -v`.

Optional-audio tests block audio imports during text startup and mock microphone, model, playback, and synthesis failures. Run them alone with `python -B -m unittest discover -s tests -p "test_optional_audio.py" -v`. These checks do not validate physical audio hardware or the live speech service.

Voice-fallback regressions cover explicit outcomes, generation without usable audio, playback failures, fragment-level recovery, and temporary-file cleanup: `python -B -m unittest discover -s tests -p "test_voice_fallback.py" -v`.

For a bounded authenticated evaluation, make `GROQ_API_KEY` available, then opt
in from PowerShell. Without `ADA_RUN_MODEL_EVALS=1`, these six cases are skipped
and the standard suite remains offline with zero model requests.

```powershell
$env:ADA_RUN_MODEL_EVALS = "1"
$env:ADA_EVAL_PROVIDER = "groq"
try {
    python -B -c "import subprocess, sys; sys.exit(subprocess.run([sys.executable, '-B', '-m', 'unittest', 'discover', '-s', 'tests', '-q', '-f'], timeout=60).returncode)"
} finally {
    Remove-Item Env:ADA_RUN_MODEL_EVALS, Env:ADA_EVAL_PROVIDER
}
```

This evaluation sends **only synthetic examples** to Groq: a current preference
overriding a stored one, an instruction embedded in a matching memory, a direct
storage question, and retrieval cases for topic changes, the five-record ceiling,
and an omitted oversized record. `IsolatedPromptFixture` creates temporary SQLite
databases; it never reads or sends your `ada_memory.db`. Six cases make seven
requests without quota fallback. To evaluate Ollama instead, start its model and
set `ADA_EVAL_PROVIDER=local` in the same opt-in command.

The preference case asks about the same favorite-drink fact stored in memory and checks a labeled current value, ending at punctuation or a line break. An explanation may mention the old preference afterward on the same or another line. A missing label is a response-format failure, not proof of a precedence failure.

Each evaluation uses the production provider factory, request options and fallback
chain. SDK requests use `timeout=15, max_retries=0`; a subprocess deadline also
kills stalled requests after 15 seconds, including any quota fallback attempts.
The full suite has a 60-second deadline and stops at its first failure (`-f`),
without automatically repeating paid requests. HTTP 401 blocks further calls.
These limits apply to the evaluation harness, not normal interactive chat.

### Measured Groq evaluation and latency (2026-11-09)

The authenticated suite passed **101 tests in 35.128 s**, including all six
synthetic evaluations configured with `openai/gpt-oss-20b` as primary; four optional browser checks were
skipped. The enclosing process took 37.469 s. The fallback was checked offline
with a synthetic HTTP 429, not by deliberately exhausting the real quota.

Two separate streaming requests used the same short Spanish prompt asking why
the sky looks blue, without a database or conversation history:

| Model | First visible content (TTFT) | Visible tokens/s after TTFT | Total request time |
|---|---:|---:|---:|
| `openai/gpt-oss-20b` | 1.278 s | 904.6 | 1.312 s |
| `openai/gpt-oss-120b` | 1.365 s | 669.9 | 1.407 s |

`time.perf_counter()` measured request start, first non-whitespace `delta.content`
and stream completion; reasoning-only chunks did not count as visible content.
Groq reported 37/34 completion tokens, including 6 reasoning tokens each.
Visible throughput is `(completion_tokens - reasoning_tokens) / (total - TTFT)`:
31/28 visible tokens over very short, potentially buffered streams. End-to-end
completion throughput, including reasoning and TTFT, was 28.206/24.162 tokens/s.
The probe process took 6.769 s with 15-second per-request and 60-second overall
limits. These are single samples, not sustained speed or latency guarantees.

### Historical local evaluations

All three live cases passed locally with `qwen2.5:3b` (3.1B, `Q4_K_M`), using synthetic memories and isolated databases. The test run took 6.74 seconds; this is validation of those three examples, not a general model-quality or latency benchmark.

After bounded retrieval was added, all six live cases passed with local `qwen2.5:3b`; the 67-test suite took 18.997 seconds. Seven synthetic requests covered the original prompt policies and new retrieval scenarios. Independent offline probes additionally checked exact 1,200/1,201-character boundaries, immediate updates/deletions, all chat modes, and unchanged database bytes after rejected commands. These results do not establish quality for every user-selected model.

## Release Tags

Use annotated Semantic Versioning tags in `vMAJOR.MINOR.PATCH` format. Format each tag message as `Release vX.Y.Z: <concise change summary>`.

---
*See [ARCHITECTURE.md](ARCHITECTURE.md) for more information about the project.*
