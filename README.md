# qwen-agent

A local tool-calling agent built from three containers:

| Component | Dir | Image (as named in `qwen-agent.yaml`) | Listens on |
|---|---|---|---|
| Model server | `serve/` | `localhost/llama-server:v0.7.0-cuda128` | 8080 |
| Agent loop | `loop/` | `localhost/qwen-agent:v4` | — |
| MCP filesystem server | `mcp-fs/` | `localhost/mcp-fs:v1` | 8000 |

## Components

### serve — llama.cpp `llama-server`

- Two-stage build. Stage 1 (`nvidia/cuda:12.8.1-devel-ubuntu24.04`) clones `ggml-org/llama.cpp` at `LLAMA_TAG` (build arg, default `v0.7.0`) and builds only the `llama-server` target with `GGML_CUDA=ON`, `CMAKE_CUDA_ARCHITECTURES=120`, `LLAMA_CURL=OFF`, `BUILD_SHARED_LIBS=OFF`, tests/examples off.
- Stage 2 (`nvidia/cuda:12.8.1-runtime-ubuntu24.04`) adds `libgomp1`, creates system user `llama` (uid 10001), copies the binary to `/usr/local/bin/llama-server`.
- `USER llama`, `EXPOSE 8080`, `ENTRYPOINT ["/usr/local/bin/llama-server"]`. No default args; model path, host, port etc. are passed at run time.
- Serves an OpenAI-compatible API; the agent uses `/v1/chat/completions` and `/health`.

### mcp-fs — MCP filesystem server

- `python:3.12-slim`, installs `mcp>=2,<3`, system user `mcpfs` (uid 10001), `WORKDIR /data`, `ENV AGENT_ROOT=/data`, `EXPOSE 8000`.
- `server.py` uses `mcp.server.mcpserver.MCPServer("filesystem")`, runs `transport="streamable-http"` on `0.0.0.0:8000`. MCP endpoint: `/mcp` (per the agent's default URL).
- `ALLOWED_ROOT = realpath($AGENT_ROOT or cwd)`. Every path is joined to the root, `realpath`-resolved, and rejected if it falls outside the root.
- Tools:
  - `list_directory(path=".")` → `{"files": [...]}` (`os.listdir`) or `{"error": ...}`
  - `read_file(path=".")` → `{"content": ...}`; refuses files > 100 KiB; opens in text mode with `errors="replace"`.

### loop — agent

- `python:3.12-slim`, installs `requests`, copies `agent.py` to `/app/`, `WORKDIR /data`, `ENV AGENT_ROOT=/data`, system user `agent` (uid 10001), `ENTRYPOINT ["python3", "/app/agent.py"]`.
- `agent.py` flow:
  1. Prompt = `argv[1]`, default `"What files are in the current directory?"`.
  2. Polls the model server health URL, then the MCP URL, with `GET` (15 attempts, 2 s apart, 2 s timeout; any status < 500 counts as ready). Exits 1 if either never responds.
  3. MCP handshake over streamable HTTP: `initialize` (protocolVersion `2026-07-28`, clientInfo `qwen-agent`/`1`), reads `Mcp-Session-Id` header, sends `notifications/initialized`, then `tools/list`. Handles plain JSON or SSE (`data: ` line) responses.
  4. Converts MCP tool schemas to OpenAI `tools` format and sends them with each chat request (`model: "default-model"`, `temperature: 0.0`, `max_tokens: 512`, 30 s timeout).
  5. Takes the first entry of `message.tool_calls` if present. Otherwise falls back to parsing the **`content` text** (`extract_tool_call`): strips the first matching wrapper of `<tool_call>`, `<tools>`, `<function>`, ```` ```json ````, ```` ``` ````, then `raw_decode`s the first `{...}`. Accepts `{"name", "arguments"}` or `{"function": {...}}`. On both paths, string `arguments` are JSON-decoded (`{}` on decode failure); dict `arguments` are used as-is.
  6. If the tool name is in the discovered set, calls `tools/call` and parses the first content item's text as JSON (falls back to `{"content": text}`). Appends the assistant message and a `role: "tool"` message, loops.
  7. No tool call found → prints the content as the final answer. Hard cap: 6 iterations.

### How they relate

```
agent-loop ──HTTP /v1/chat/completions, /health──▶ serve (llama-server :8080)
     │
     └──MCP streamable HTTP /mcp──▶ mcp-fs (:8000) ──reads──▶ /data (sandbox/)
```

The agent never touches the filesystem itself; file access goes through mcp-fs.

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

From `~/qwen-agent`:

```sh
podman build -t localhost/llama-server:v0.7.0-cuda128 serve/
# optional: --build-arg LLAMA_TAG=v0.7.0  (this is the default)

podman build -t localhost/qwen-agent:v4 loop/

podman build -t localhost/mcp-fs:v1 mcp-fs/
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

Flags from the `mcp-fs` entry in the manifest; the `-p` mapping comes from the agent's `MCP_FS_URL` default.

```sh
podman run --rm --name mcp-fs \
  --user 10001 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  -v /home/valkyrie/qwen-agent/sandbox:/data:ro \
  -p 127.0.0.1:18000:8000 \
  localhost/mcp-fs:v1
```

### loop

`--network host` is needed so the agent's `127.0.0.1:18080` / `127.0.0.1:18000` defaults reach the ports published above. Alternatively set `LLAMA_API_URL`, `LLAMA_HEALTH_URL`, `MCP_FS_URL` with `-e`.

```sh
podman run --rm --name agent-loop \
  --network host \
  --user 10001 \
  --read-only \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  localhost/qwen-agent:v4 \
  "Read every file in the current directory and summarize what they say."
```

## Pod manifest (`qwen-agent.yaml`)

Run with `podman kube play qwen-agent.yaml`.

Declares a `v1` Pod `qwen-agent`, `restartPolicy: Never`, with:

- **qwen-serve** — image `localhost/llama-server:v0.7.0-cuda128`; args as in the standalone command above; `resources.limits: nvidia.com/gpu=all: 1`; `runAsUser: 10001`, `allowPrivilegeEscalation: false`, drop `ALL`; volume `model` at `/models/qwen.gguf` (ro).
- **agent-loop** — image `localhost/qwen-agent:v4`; arg `"Read every file in the current directory and summarize what they say."`; env `LLAMA_API_URL=http://127.0.0.1:8080/v1/chat/completions`, `MCP_FS_URL=http://127.0.0.1:8000/mcp`, `LLAMA_HEALTH_URL=http://127.0.0.1:8080/health`; `runAsUser: 10001`, `readOnlyRootFilesystem: true`, `allowPrivilegeEscalation: false`, drop `ALL`; no volumes.
- **mcp-fs** — image `localhost/mcp-fs:v1`; no args or env; same security context as agent-loop; volume `agent` at `/data` (ro).
- **Volumes** — `model`: hostPath file `/home/valkyrie/models/Qwen2.5-Coder-14B-Instruct-Q5_K_M.gguf` (clean non-AWQ conversion); `agent`: hostPath directory `/home/valkyrie/qwen-agent/sandbox`.

The AWQ-derived file, `/home/valkyrie/models/qwen2.5-coder-14b-instruct-q5_k_m.gguf`, is still in the same directory. It is not used by the manifest; it is kept as a known-degraded control for comparison (see Findings).

Not declared:

- No `readOnlyRootFilesystem` on qwen-serve. Deliberate: CDI GPU injection fails with it set, because the nvidia-cdi-hook needs to write symlinks and rebuild `ld.so.cache`.
- No `ports` / `hostPort` entries (not needed for in-pod traffic; nothing is reachable from the host).

The mcp-fs container, `MCP_FS_URL`, `LLAMA_HEALTH_URL` and the sandbox mount on mcp-fs, listed as missing in the previous revision, are now present.

## Directory layout

```
qwen-agent/
├── qwen-agent.yaml        # pod manifest
├── serve/
│   ├── Containerfile      # llama-server, CUDA 12.8, sm_120
│   ├── server.log         # captured llama-server log
│   ├── server-baseline.log  # tool-call investigation, without --jinja
│   └── server-jinja.log     # tool-call investigation, with --jinja
├── loop/
│   ├── Containerfile
│   └── agent.py           # agent loop
├── mcp-fs/
│   ├── Containerfile
│   ├── requirements.txt   # mcp>=2,<3
│   └── server.py          # MCP filesystem server
└── sandbox/               # mounted at /data; notes.txt, testfile.txt, todo.txt
```

## Known issues / gotchas

- **Structured `tool_calls` (resolved).** `agent.py` now checks `message.tool_calls` first and falls back to text parsing, so the loop handles both paths. A `null` `content` is coerced to `""`. See Findings for why this model's calls arrive in `content`.
- **Model wraps tool calls in `<tools>` (resolved).** `<tools>` is now in `WRAPPERS`.
- Only the first tool call per assistant turn is handled.
- History messages are not OpenAI-spec: the assistant message carries no `tool_calls`, and the `tool` message has `name` but no `tool_call_id`. Observed symptom: the model sometimes addresses the tool output as if it came from the user ("Thank you for the content of todo.txt").
- The AWQ-derived GGUF stopped early on a multi-file task where the clean GGUF completed it. One trial each; see Findings.
- `wait_for` treats any HTTP status < 500 as ready. A bare `GET` to the MCP endpoint returns 400, which is therefore correctly treated as ready.
- `max_tokens: 512` and a 30 s request timeout per turn; 6-iteration cap.
- `CMAKE_CUDA_ARCHITECTURES=120` only builds kernels for sm_120 GPUs.
- `serve/server.log` shows `n_slots = 4`, while the manifest passes `--parallel 1`; the log was not produced with the current args (or the arg is not taking effect).
- `server.log` warns no API key is set and CORS allows all origins. llama-server and mcp-fs both bind `0.0.0.0`; neither has auth.
- GPU is requested as `resources.limits` key `nvidia.com/gpu=all` (CDI device-name form, not a Kubernetes resource name). This form works with `podman kube play` as used here: the pod has run end to end with the model loaded on the GPU.
- `AGENT_ROOT` in the loop image is unused.
- `read_file` defaults to `path="."`, which is a directory and returns an error. The 100 KiB constant is named `THRESHOLD_BINARY` but there is no binary detection.
- All images run as uid 10001; host mounts (model file, `sandbox/`) must be readable by that uid as mapped by podman.
- Operational:
  - Run `podman pod rm -f qwen-agent` before every `kube play`.
  - Check `podman ps` for containers holding VRAM before starting the model.

## Findings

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
