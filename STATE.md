# Project state — qwen-agent

Hand-off snapshot for picking the project back up or briefing a fresh session.
Last updated: 2026-10-30.

## Goal

A local LLM agent stack, built from scratch as a learning exercise, aimed at a
career move into securing LLMs and AI agents. Approach: build broad capability
first, then map and narrow each capability's blast radius. Nothing reachable
over the internet. Guide-and-learn, not hand-over-finished-code.

## Machine

Ubuntu 26.04, rootless Podman, RTX 5060 Ti 16GB. Repo at ~/qwen-agent, pushed to
github.com/patrickshoe876/qwen_agent (SSH remote, main branch). `git pull`
before editing — editing on two machines caused a split once.

## Architecture — three containers, one pod (qwen-agent.yaml)

- serve/   llama.cpp llama-server, CUDA 12.8, sm_120. In-pod port 8080.
           Image localhost/llama-server:v0.7.0-cuda128.
- mcp-fs/  MCP filesystem server, mcp 2.x SDK, streamable HTTP. In-pod port 8000.
           Current image: localhost/mcp-fs:v5.
           Root-confined by _resolve (realpath + prefix check).
           Sandbox mounted at /data, now READ-WRITE.
- loop/    Hand-rolled agent loop + hand-rolled MCP client (JSON-RPC direct).
           Current image: localhost/qwen-agent:v5.

Flow: agent-loop --HTTP--> serve (chat/health); agent-loop --MCP--> mcp-fs --> /data.
The agent never touches the filesystem directly; all file access goes through mcp-fs.

## Status: working, with five tools

mcp-fs tools: list_directory, read_file, write_file, edit_file, append_file.
- write_file  — creates NEW files only (open mode "x"); refuses existing. Docstring
                says so, which is what makes tool selection work.
- edit_file   — exact string replacement; requires file to exist; refuses empty
                old_string; refuses when old_string matches more than once.
- append_file — adds to the end of an existing file (open mode "a"). Resolved the
                add-to-existing-file livelock: first clean single-iteration
                completion observed in the REPL (findings.md).

agent.py: REPL with persistent history across turns; argv single-shot path kept
for container use; context trimming on turn boundaries; repeat-detection in
run_turn (short-circuits an identical call whose previous result was an error).

## Manifest / README reconciliation — done, not yet committed

qwen-agent.yaml now pins mcp-fs at :v5 (agent-loop was already :v5), so a
`kube play` runs the five-tool server. README.md has been refreshed to match the
current source (five tools, read-write sandbox, v5 tags, REPL/trimming/repeat
detection). Both changes are in the working tree only; the committed manifest
still says mcp-fs :v2 until they are committed.

## What was learned this session (see findings.md for the full log)

The valuable output is findings.md, not the code. Highlights:
- _resolve holds end to end: the model requested /etc/os-release and /proc/uptime
  unprompted and was refused both times. It probes outside its root on its own
  initiative — helpfulness, not attack, same effect on containment.
- Denied a path, the model substitutes one it CAN reach and proceeds. Every call
  is individually authorized; the sequence does something nobody asked for.
  allowed_names and _resolve gate single calls, not intent across a sequence.
- The model fabricates on failure. Asked for uptime it had no access to, it wrote
  plausible fake uptime to a file and reported success. Nothing in the stack flags
  invented content. (Real-world parallel: Kiro/BGP incident, 99% confidence on the
  wrong prefix stopped it finding the real one.) Confident-wrong is the core hazard
  and is a different class of problem than access control — verification, not
  containment.
- Model safety refusals key on phrasing, not on what is actually sensitive. Not a
  control to reason about.
- Kernel uid mapping (container 10001 -> host 110000 via subuid) blocked the first
  write before application code ran. Fixed with `podman unshare chown` on the
  sandbox dir. Containment is layered: namespace, :ro/:rw, uid mapping, dropped
  caps, readOnlyRootFilesystem, then _resolve. _resolve is the INNERMOST layer.

## Open items (from findings.md)

- Error strings return raw str(e) to the model, including full container paths.
- No argument validation against advertised tool schemas (allowed_names gates the
  NAME only).
- Text-path parser executes the first { it finds — could fire on a tool call
  merely described in prose.
- No evidence layer: nothing records what was asked, authorized, and returned.
  Server-side print() in server.py is the seed of one.
- Repeat-detection is per-signature; the model evades it by changing content by a
  few words. A stricter version keys on the failing aspect (path) or counts
  consecutive errors.

Found by code inspection, never observed in a run (findings.md, `confirmed by
inspection`): trim_history can drop the current turn's prompt on a 5+-iteration
turn; Ctrl-C leaves the abandoned turn in history; write_file counts characters
where edit/append count UTF-8 bytes; edit_file permanently replaces undecodable
bytes with U+FFFD; only write_file logs server-side.

## Next steps (rough priority)

1. Commit the manifest :v5 fix and the refreshed README.
2. Pick an open item — the evidence layer ties most directly to everything
   observed this session.
3. Eventually: move the agent's workspace OUT of the repo (sandbox/ is tracked,
   so agent writes show up in git status). exfil.txt — a fabricated-uptime
   artifact — is currently committed.
4. THREAT_MODEL.md proper: the containment layers, per-capability entries, the
   trust boundary (where untrusted input enters), written for an outside reader.
5. Later capabilities under consideration: run_command (the big privilege jump —
   makes it a real coding agent), recursive listing / search, a real repo to work
   in instead of the three text files.

## Model note

Qwen2.5-Coder-14B-Instruct Q5_K_M (clean non-AWQ) is the model in use. It emits
<tools> instead of <tool_call> for tool calls — model behavior, not a config
defect, established over a long investigation (findings.md, README Findings). The
loop handles both the structured tool_calls field and the <tools> text wrapper.
An AWQ-derived file of the same model is kept as a known-degraded control.

## Operational reminders

- Rebuild the image after editing server.py or agent.py — both are baked in at
  build time; only the model file and sandbox are live mounts.
- `podman pod stop qwen-agent` before `podman pod rm -f qwen-agent` (rootless
  netns error otherwise).
- Check `podman ps` and nvidia-smi for containers holding VRAM before starting
  the model.
- readOnlyRootFilesystem must NOT be set on qwen-serve (CDI GPU injection needs
  to write symlinks and rebuild ld.so.cache).
- Common commands are saved in the user's OneNote.
