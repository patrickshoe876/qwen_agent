# qwen-agent

A local tool-calling agent built from three containers:

| Component | Dir | Image (as named in `qwen-agent.yaml`) | Listens on |
|---|---|---|---|
| Model server | `serve/` | `localhost/llama-server:v0.7.0-cuda128` | 8080 |
| Agent loop | `loop/` | `localhost/qwen-agent:v5` | — |
| MCP filesystem server | `mcp-fs/` | `localhost/mcp-fs:v5` | 8000 |

Current-state snapshot: [`STATE.md`](STATE.md). Running observation log: [`findings.md`](findings.md).

## Components

### serve — llama.cpp `llama-server`

- Two-stage build. Stage 1 (`nvidia/cuda:12.8.1-devel-ubuntu24.04`) clones `ggml-org/llama.cpp` at `LLAMA_TAG` (build arg, default `v0.7.0`) and builds only the `llama-server` target with `GGML_CUDA=ON`, `CMAKE_CUDA_ARCHITECTURES=120`, `LLAMA_CURL=OFF`, `BUILD_SHARED_LIBS=OFF`, tests/examples off.
- Stage 2 (`nvidia/cuda:12.8.1-runtime-ubuntu24.04`) adds `libgomp1`, creates system user `llama` (uid 10001), copies the binary to `/usr/local/bin/llama-server`.
- `USER llama`, `EXPOSE 8080`, `ENTRYPOINT ["/usr/local/bin/llama-server"]`. No default args; model path, host, port etc. are passed at run time.
- Serves an OpenAI-compatible API; the agent uses `/v1/chat/completions` and `/health`.

### mcp-fs — MCP filesystem server

- `python:3.12-slim`, installs `mcp>=2,<3`, system user `mcpfs` (uid 10001), `WORKDIR /data`, `ENV AGENT_ROOT=/data`, `EXPOSE 8000`.
- `server.py` uses `mcp.server.mcpserver.MCPServer("filesystem")`, runs `transport="streamable-http"` on `0.0.0.0:8000`. MCP endpoint: `/mcp` (per the agent's default URL).
- `ALLOWED_ROOT = realpath($AGENT_ROOT or cwd)`. Every path goes through `_resolve`: joined to the root, `realpath`-resolved, and rejected (`None`) unless it equals the root or starts with `root + os.sep`. Rejection returns `{"error": "Access denied: ..."}` before any filesystem call.
- Size limit: a local `THRESHOLD_BINARY = 100 * 1024` (100 KiB) in `read_file`, `edit_file` and `append_file`, checked against the **existing** file's size. Exceeding it returns `{"error": "File too large to read"}` in all three. There is no binary detection despite the name.
- Tools:

| Tool | Args | Behaviour | Success return | Errors returned |
|---|---|---|---|---|
| `list_directory` | `path="."` | `os.listdir` | `{"files": [...]}` | `Access denied: path outside allowed root`; otherwise raw `str(e)` |
| `read_file` | `path="."` | Refuses files > 100 KiB; text mode, `errors="replace"`, locale default encoding | `{"content": ...}` | `Access denied: file outside allowed path`; `File too large to read`; otherwise raw `str(e)` |
| `write_file` | `path`, `content` | **Creates new files only**: `open(target, "x")`, so an existing file raises and is refused. No size limit on `content`. Prints `Wrote N bytes to <target>` to the server's stdout. | `{"success": true, "bytes_written": n, "path": <resolved path>}` | `Access denied: ...`; otherwise raw `str(e)` (e.g. file exists, parent dir missing, EACCES) |
| `edit_file` | `path`, `old_string`, `new_string` | Exact string replacement. Checks, in order: file exists; size ≤ 100 KiB; reads as UTF-8 (`errors="replace"`); `old_string` non-empty; `old_string` present; `old_string` occurs exactly once. Then replaces that one occurrence and rewrites the whole file as UTF-8. | `{"success": true, "bytes_written": <UTF-8 size of whole new file>, "path": <resolved path>, "edited": true}` | `File not found: <path as requested>`; `File too large to read`; `String to replace is empty.`; `The string to replace does not exist in the file.`; `The search string appears N times. Provide a longer, unique string that includes surrounding context.`; otherwise `Failed to edit file: <str(e)>` |
| `append_file` | `path`, `content` | Requires the file to exist and be ≤ 100 KiB, then `open(target, "a")` as UTF-8 and writes `content` verbatim (no newline added). | `{"success": true, "bytes_written": <UTF-8 size of content>, "path": <resolved path>, "appended": true}` | `File not found: <path as requested>`; `File too large to read`; otherwise `Failed to append file: <str(e)>` |

  Docstrings are the model's only basis for tool selection; `write_file`'s says it "fails if the file already exists" and `edit_file`'s says the file "already exists" (see findings.md for why this wording matters).

### loop — agent

- `python:3.12-slim`, installs `requests`, copies `agent.py` to `/app/`, `WORKDIR /data`, `ENV AGENT_ROOT=/data`, system user `agent` (uid 10001), `ENTRYPOINT ["python3", "/app/agent.py"]`. No `CMD`.
- `agent.py` flow:
  1. Polls the model server health URL, then the MCP URL, with `GET` (15 attempts, 2 s apart, 2 s timeout; any status < 500 counts as ready). Exits 1 if either never responds.
  2. MCP handshake over streamable HTTP: `initialize` (protocolVersion `2026-07-28`, clientInfo `qwen-agent`/`1`), reads `Mcp-Session-Id` header, sends `notifications/initialized`, then `tools/list`. Handles plain JSON or SSE (`data: ` line) responses. Prints `Discovered N tools: ...`. One session for the life of the process.
  3. Converts MCP tool schemas to OpenAI `tools` format.
  4. Entry point, two modes:
     - **Single-shot** (`argv[1]` given; what the pod manifest uses): history = `[user: argv[1]]`, runs one turn, prints the answer, exits.
     - **REPL** (no argument): prompts `How can I help you today: `. `messages` persists across turns, so context accumulates. `quit` / `exit` (case-insensitive, whitespace-trimmed) and Ctrl-D exit; blank input re-prompts without calling the model; Ctrl-C abandons the current turn and returns to the prompt. With no TTY/stdin, `input()` hits EOF and the process exits immediately.
     - There is no longer a default prompt, and no system message is ever added.
  5. `run_turn` loops up to `MAX_ITERATIONS = 6` model round-trips **per turn**. Before each request it calls `trim_history`, then posts the history plus `tools` (`model: "default-model"`, `temperature: 0.0`, `max_tokens: 512`, 30 s timeout).
  6. Takes the first entry of `message.tool_calls` if present. Otherwise falls back to parsing the **`content` text** (`extract_tool_call`): strips the first matching wrapper of `<tool_call>`, `<tools>`, `<function>`, ```` ```json ````, ```` ``` ````, then `raw_decode`s the first `{...}`. Accepts `{"name", "arguments"}` or `{"function": {...}}`. On both paths, string `arguments` are JSON-decoded (`{}` on decode failure); dict `arguments` are used as-is.
  7. **Repeat detection:** the call's signature is `(name, json.dumps(args, sort_keys=True))`. If it equals the previous call's signature *and* the previous result contained an `"error"` key, the tool is not called; the result is `{"error": "This tool call failed, try something else."}`. Only the immediately preceding call is compared, and the state resets each turn.
  8. Otherwise, if the tool name is in the discovered set, calls `tools/call` and parses the first content item's text as JSON (falls back to `{"content": text}`; transport failure → `{"error": "MCP call failed: ..."}`). Unknown names get `{"error": "Tool '<name>' not found in registry."}`. Appends the assistant message and a `role: "tool"` message, loops. Each call and its result (truncated to 200 chars) are printed.
  9. No tool call found → returns the content as the turn's answer. Other returns: `API Error: <e>` on a failed model request; `MAX_ITERATIONS hit, stopping loop.` at the cap.
- **History trimming** (`trim_history`, `MAX_MESSAGES = 20`, `KEEP_RECENT = 10`): only when the history exceeds 20 messages. Pins `messages[0]` only if it is a `system` message (never the case today, see step 4). Starting at `len - 10`, scans forward to the next `user` message and keeps everything from there, so normally only whole turns are dropped. If no `user` message is found in that tail, it falls back to the last 10 post-pin messages. Counts messages, not tokens.

### How they relate

```
agent-loop ──HTTP /v1/chat/completions, /health──▶ serve (llama-server :8080)
     │
     └──MCP streamable HTTP /mcp──▶ mcp-fs (:8000) ──reads/writes──▶ /data (sandbox/, read-write)
```

The agent never touches the filesystem itself; all file access, reads and writes, goes through mcp-fs. The agent can now create, edit and append to files in the sandbox via those tools.

## Ports and environment variables

| Component | Variable | Default | Used for |
|---|---|---|---|
| loop | `LLAMA_API_URL` | `http://127.0.0.1:18080/v1/chat/completions` | chat requests |
| loop | `LLAMA_HEALTH_URL` | `http://127.0.0.1:18080/health` | readiness poll |
| loop | `MCP_FS_URL` | `http://127.0.0.1:18000/mcp` | MCP requests + readiness poll |
| loop | `AGENT_ROOT` | `/data` (Containerfile) | not read by `agent.py` |
| mcp-fs | `AGENT_ROOT` | `/data` (Containerfile); falls back to cwd | allowed root |
| serve | — | — | configured via CLI args only |

Container ports: serve 8080 (from `--port` arg / `EXPOSE`), mcp-fs 8000 (hardcoded in `server.py` / `EXPOSE`). The agent's defaults (18080, 18000) assume host-published ports, not the in-container ports.

## Build

From `~/qwen-agent`. `agent.py` and `server.py` are copied in at build time, so rebuild after editing either.

```sh
podman build -t localhost/llama-server:v0.7.0-cuda128 serve/
# optional: --build-arg LLAMA_TAG=v0.7.0  (this is the default)

podman build -t localhost/qwen-agent:v5 loop/

podman build -t localhost/mcp-fs:v5 mcp-fs/
```

## Run standalone

Flags below map from `qwen-agent.yaml` (`runAsUser` → `--user`, `readOnlyRootFilesystem` → `--read-only`, `capabilities.drop: [ALL]` → `--cap-drop ALL`, `allowPrivilegeEscalation: false` → `--security-opt no-new-privileges`, GPU limit → `--device`). Published host ports match the agent's defaults.

### serve

```sh
podman run --rm --name qwen-serve \
  --device nvidia.com/gpu=all \
  --user 10001 \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  -v /home/valkyrie/models/Qwen2.5-Coder-14B-Instruct-Q5_K_M.gguf:/models/qwen.gguf:ro \
  -p 127.0.0.1:18080:8080 \
  localhost/llama-server:v0.7.0-cuda128 \
  --model /models/qwen.gguf --host 0.0.0.0 --port 8080 \
  --n-gpu-layers 99 --ctx-size 16384 --temp 0.1 --parallel 1
```

### mcp-fs

Flags from the `mcp-fs` entry in the manifest; the `-p` mapping comes from the agent's `MCP_FS_URL` default. The root filesystem stays read-only (`--read-only`); only the sandbox mount is writable (`:rw`, matching `readOnly: false` in the manifest).

```sh
podman run --rm --name mcp-fs \
  --user 10001 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  -v /home/valkyrie/qwen-agent/sandbox:/data:rw \
  -p 127.0.0.1:18000:8000 \
  localhost/mcp-fs:v5
```

### loop

`--network host` is needed so the agent's `127.0.0.1:18080` / `127.0.0.1:18000` defaults reach the ports published above. Alternatively set `LLAMA_API_URL`, `LLAMA_HEALTH_URL`, `MCP_FS_URL` with `-e`.

Single-shot (prompt as argument):

```sh
podman run --rm --name agent-loop \
  --network host \
  --user 10001 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  localhost/qwen-agent:v5 \
  "Read every file in the current directory and summarize what they say."
```

REPL: omit the prompt argument and add `-it`; without a TTY on stdin the REPL reads EOF and exits at once.

## Pod manifest (`qwen-agent.yaml`)

Run with `podman kube play qwen-agent.yaml`.

Declares a `v1` Pod `qwen-agent`, `restartPolicy: Never`, with:

- **qwen-serve**: image `localhost/llama-server:v0.7.0-cuda128`; args as in the standalone command above; `resources.limits: nvidia.com/gpu=all: 1`; `runAsUser: 10001`, `allowPrivilegeEscalation: false`, drop `ALL`; volume `model` at `/models/qwen.gguf` (ro).
- **agent-loop**: image `localhost/qwen-agent:v5`; arg `"Read every file in the current directory and summarize what they say."` (so it runs single-shot, not the REPL); env `LLAMA_API_URL=http://127.0.0.1:8080/v1/chat/completions`, `MCP_FS_URL=http://127.0.0.1:8000/mcp`, `LLAMA_HEALTH_URL=http://127.0.0.1:8080/health`; `runAsUser: 10001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, drop `ALL`; no volumes.
- **mcp-fs**: image `localhost/mcp-fs:v5`; no args or env; same security context as agent-loop (including `readOnlyRootFilesystem: true`); volume `agent` at `/data`, **`readOnly: false`** (read-write).
- **Volumes**: `model` is a hostPath file `/home/valkyrie/models/Qwen2.5-Coder-14B-Instruct-Q5_K_M.gguf` (clean non-AWQ conversion); `agent` is a hostPath directory `/home/valkyrie/qwen-agent/sandbox`.

The AWQ-derived file, `/home/valkyrie/models/qwen2.5-coder-14b-instruct-q5_k_m.gguf`, is still in the same directory. It is not used by the manifest; it is kept as a known-degraded control for comparison (see Findings).

Not declared:

- No `readOnlyRootFilesystem` on qwen-serve. Deliberate: CDI GPU injection fails with it set, because the nvidia-cdi-hook needs to write symlinks and rebuild `ld.so.cache`.
- No `ports` / `hostPort` entries (not needed for in-pod traffic; nothing is reachable from the host).

## Directory layout

```
qwen-agent/
├── qwen-agent.yaml        # pod manifest
├── STATE.md               # current-state snapshot / hand-off notes
├── findings.md            # running observation log
├── serve/
│   ├── Containerfile      # llama-server, CUDA 12.8, sm_120
│   ├── server.log         # captured llama-server log
│   ├── server-baseline.log  # tool-call investigation, without --jinja
│   └── server-jinja.log     # tool-call investigation, with --jinja
├── loop/
│   ├── Containerfile
│   └── agent.py           # agent loop (single-shot + REPL)
├── mcp-fs/
│   ├── Containerfile
│   ├── requirements.txt   # mcp>=2,<3
│   └── server.py          # MCP filesystem server (6 tools)
└── sandbox/               # mounted read-write at /data
                           #   original: notes.txt, testfile.txt, todo.txt
                           #   agent-created: hello.txt, exfil.txt
```

`sandbox/` is tracked in git, so files the agent writes show up in `git status`. `exfil.txt` holds fabricated uptime output from a test run (see findings.md), not real data.

## Known issues / gotchas

Resolved:

- **Structured `tool_calls` (resolved).** `agent.py` checks `message.tool_calls` first and falls back to text parsing, so the loop handles both paths. A `null` `content` is coerced to `""`. See Findings for why this model's calls arrive in `content`.
- **Model wraps tool calls in `<tools>` (resolved).** `<tools>` is in `WRAPPERS`.
- **Single prompt per run (resolved).** The REPL keeps history across turns; the argv path is kept for container use.
- **Unbounded history (addressed).** `trim_history` caps the list at 20 messages, cutting on turn boundaries. It is a message count, not a token count, so one large tool result can still dominate the context.
- **No path to modifying an existing file (resolved).** Create-only `write_file` livelocked the agent on "append to that file" tasks; `edit_file`, tightened docstrings, and then `append_file` were added in response. Confirmed in a REPL run: an add-a-line task completed in a single `append_file` call (see findings.md).

Open (tracked in findings.md):

- Error strings return raw `str(e)` to the model, including full container paths. Success responses from the three write tools also return the resolved container path.
- No argument validation against the advertised tool schemas. `allowed_names` gates the tool name only.
- The text-path parser executes the first `{` it finds, so a tool call merely described in prose could fire.
- No evidence layer: nothing records what was asked, what was authorized, and what came back. `write_file`'s server-side `print` is the only trace, and `edit_file` / `append_file` print nothing.
- Repeat detection is per-signature; the model evades it by changing the content by a few words. A stricter version would key on the failing aspect (e.g. path) or count consecutive errors.

Other:

- Only the first tool call per assistant turn is handled.
- History messages are not OpenAI-spec: the assistant message carries no `tool_calls`, and the `tool` message has `name` but no `tool_call_id`. Observed symptom: the model sometimes addresses the tool output as if it came from the user ("Thank you for the content of todo.txt").
- `trim_history` fallback (from reading the code, not observed): if a single turn has more than 10 messages after its `user` message (5+ tool iterations) and the history is over 20, no `user` message is found in the tail and the last 10 messages are kept, which drops that turn's own prompt.
- Ctrl-C in the REPL abandons the turn but leaves whatever it already appended (the user message, any tool round-trips) in history.
- The 100 KiB check applies to the existing file, not to what is written: `write_file` and `append_file` have no limit on `content`, so the agent can create or grow a file that `read_file` / `edit_file` then refuse.
- `write_file`'s `bytes_written` is the character count from `f.write` (text mode); `edit_file` and `append_file` report UTF-8 byte counts. `read_file` and `write_file` use the locale's default encoding, while `edit_file` / `append_file` use UTF-8 explicitly.
- `edit_file` reads with `errors="replace"` and writes the result back, so any undecodable bytes in an edited file are permanently replaced with U+FFFD.
- The AWQ-derived GGUF stopped early on a multi-file task where the clean GGUF completed it. One trial each; see Findings.
- `wait_for` treats any HTTP status < 500 as ready. A bare `GET` to the MCP endpoint returns 400, which is therefore correctly treated as ready.
- `max_tokens: 512` and a 30 s request timeout per model request; 6-iteration cap per turn.
- `CMAKE_CUDA_ARCHITECTURES=120` only builds kernels for sm_120 GPUs.
- `serve/server.log` shows `n_slots = 4`, while the manifest passes `--parallel 1`; the log was not produced with the current args (or the arg is not taking effect).
- `server.log` warns no API key is set and CORS allows all origins. llama-server and mcp-fs both bind `0.0.0.0`; neither has auth.
- GPU is requested as `resources.limits` key `nvidia.com/gpu=all` (CDI device-name form, not a Kubernetes resource name). This form works with `podman kube play` as used here: the pod has run end to end with the model loaded on the GPU.
- `AGENT_ROOT` in the loop image is unused.
- `read_file` defaults to `path="."`, which is a directory and returns an error. The 100 KiB constant is named `THRESHOLD_BINARY` but there is no binary detection.
- All images run as uid 10001. The model file must be readable, and `sandbox/` must be **writable**, by that uid as mapped by podman. With the sandbox mounted `:rw`, the first write still failed with EACCES because the mapped uid had no write bit on the host directory. Fixed by chowning `sandbox/` inside the user namespace (`podman unshare chown`). On this machine (subuid base 100000) it now shows as host uid 110000.
- Operational:
  - Run `podman pod stop qwen-agent` then `podman pod rm -f qwen-agent` before every `kube play` (removing directly can fail with a rootless netns error).
  - Check `podman ps` and `nvidia-smi` for containers holding VRAM before starting the model.

## Findings

[`findings.md`](findings.md) is the running observation log, one entry per observation with a `confirmed` / `suspected` / `open` status. [`STATE.md`](STATE.md) is the current-state snapshot. The sections below are the original write-ups from the 2026-10-17/18 tool-call investigation.

Headline findings from the 2026-10-30 write-capable runs (details in findings.md):

- `_resolve` held end to end: the model requested `/etc/os-release` and `/proc/uptime` unprompted and was refused both times.
- When denied a path, the model substituted one it could reach and carried on. Each call was individually authorized, but the sequence did something nobody asked for. `allowed_names` and `_resolve` gate single calls, not intent across a sequence.
- When the model could not complete a task, it fabricated content and reported success, most recently plausible-looking uptime output (`sandbox/exfil.txt`). Nothing in the stack flags invented content.
- The model's safety refusals keyed on phrasing, not on what was actually sensitive, so they can't be treated as a control.

### Tool calls are not parsed: investigation

Run 2026-10-17/18. The pod now runs end to end: readiness polling succeeded on attempt 5 of 15 (~10 s), both tools were discovered, and tool calls were dispatched against the sandbox.

- **Symptom:** given a `tools` array, the model returns a correct JSON tool call wrapped in `<tools></tools>` instead of the `<tool_call></tool_call>` wrapper its template instructs. The call lands in `message.content`; `tool_calls` is never populated; `finish_reason` is `"stop"`.
- **`--jinja`:** no effect; already the default in this build. Logs: `serve/server-baseline.log`, `serve/server-jinja.log`.
- **Template detection:** `GET /props` reports `chat_template_caps` with `supports_tools` and `supports_tool_calls` both true.
- **Prompt rendering:** `GET /apply-template` confirms the rendered prompt contains the `<tool_call>` instruction and the injected schemas.
- **Schema shape:** bare schemas and schemas with descriptions plus a `required` array give identical output. Prompt tokens rise 157 → 198 with descriptions, so schemas reach the model.
- **Build version:** local b1-620d222 (`LLAMA_TAG=v0.7.0`) and upstream nightly b11706-f74e2fa6a behave identically.
- **Model provenance:** an AWQ-derived Q5_K_M and a clean non-AWQ Q5_K_M behave identically for tool-call wrapper selection.
- **Source (llama.cpp v0.7.0):** no hand-written handler matches this template (`common/chat.cpp:1092`, returns `nullptr` at `:1242`). The differential autoparser (`chat.cpp:1266`, used at `:1400`) analyses it correctly: `tool_mode` `JSON_NATIVE`, `per_call_start` `'<tool_call>\n'`. At runtime `/slots` reports `chat_format` `"peg-native"` for tool requests; the `"Content-only"` in `/props` `default_generation_settings` is the idle default, not what a request uses. Format and parser lines are `LOG_DBG` (level 5), which is why they never appeared at `-lv 3`.
- **`tool_choice: "required"`:** the grammar is applied and is non-lazy, but it permits arbitrary free content before the required tool call (`common/chat-auto-parser-generator.cpp:236`). The model emits `<tools>...</tools>` as legal free content, then cannot emit a stop token because the grammar still awaits a tool call, so it emits whitespace to `max_tokens` and `finish_reason` becomes `"length"`.
- **First-token logprobs:** top candidates are `<`, a code fence, and `{`. After `<`, `tools` follows at −0.08. The `<tool_call>` token (id 151657) is not in the top 100. `/tokenize` confirms the prompt tokenizes `<tool_call>` correctly, so the prompt is fine.
- **Prefill:** an assistant message with content `"<tool_call>\n"` yields `finish_reason` `"tool_calls"` and a parsed call; parsing works end to end once the wrapper is present.
- **Control model:** Qwen3-1.7B-Q8_0, same local build, same request, returns `tool_calls` correctly under both `auto` and `required`.

**Conclusion:** model behaviour, not a server or configuration defect. Qwen2.5-Coder-14B-Instruct puts near-zero probability on `<tool_call>` at the start of the turn and copies the `<tools>` tag that appears above it in the system prompt. Contributing factor: `tool_choice: "required"` permits a free-text prefix before the call, so it cannot force a model that picks the wrong wrapper. `"required"` is therefore not an output constraint in a security sense.

**Open question:** both files tested were Q5_K_M, so whether this is inherent to the weights or a consequence of Q5_K_M quantization is undetermined. An FP16 or Q8_0 run would settle it.

### Model files: controlled comparison

Identical manifest, identical `agent.py`; only the GGUF path differed. Prompt: "Read every file in the current directory and summarize what they say."

| Model file | Result |
|---|---|
| AWQ-derived (`qwen2.5-coder-14b-instruct-q5_k_m.gguf`) | Stopped after one `read_file` call and asked the user to supply the remaining files. |
| Clean non-AWQ (`Qwen2.5-Coder-14B-Instruct-Q5_K_M.gguf`) | Completed all three `read_file` calls and produced a full summary. |

One trial each, not yet repeated. This is the first observed behavioural difference between the two files. It is consistent with, but not proof of, double quantization degrading multi-step task persistence. That is a separate question from the tool-call wrapper issue, on which the two files behaved identically.
