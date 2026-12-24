# Project state — qwen-agent

Hand-off snapshot for picking the project back up or briefing a fresh session.
Last updated: 2026-12-24.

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
           Image: localhost/llama-server, at the tag named in qwen-agent.yaml.
- mcp-fs/  MCP filesystem server, mcp 2.x SDK, streamable HTTP. In-pod port 8000.
           Current image: localhost/mcp-fs, at the tag named in qwen-agent.yaml.
           Root-confined by _resolve (realpath + prefix check).
           Sandbox mounted at /data, READ-WRITE. Audit log mounted at
           /evidence (outside the root, so no tool can reach it).
- loop/    Hand-rolled agent loop + hand-rolled MCP client (JSON-RPC direct).
           Current image: localhost/qwen-agent, at the tag named in qwen-agent.yaml.

Flow: agent-loop --HTTP--> serve (chat/health); agent-loop --MCP--> mcp-fs --> /data.
mcp-fs also appends one audit record per tool call to /evidence/mcp-fs.jsonl.
The agent never touches the filesystem directly; all file access goes through mcp-fs.

## Status: working, seven tools, server-side audit layer

mcp-fs tools: list_directory, read_file, grep, find_files, write_file, edit_file,
append_file. All seven enabled in the manifest via ENABLED_TOOLS (the server
default is still the four read-only ones).
- write_file  — creates NEW files only unless overwrite=True. Docstring says so,
                which is what makes tool selection work.
- edit_file   — exact string replacement; requires file to exist; refuses empty
                old_text; refuses when old_text matches more than once.
- grep        — content search; caps at 200 results, 5000 files scanned, a 5s time
                budget and a 200-character pattern.
- find_files  — glob name search; caps at 200 results.
- append_file — back. Adds to the end of an existing file only (creating is
                write_file's job). Its introduction had resolved the
                add-to-existing-file livelock (findings.md).

Audit layer (mcp-fs/server.py, built 2026-12-22, image mcp-fs:v7):
- Fail-closed startup: if EVIDENCE_PATH (default /evidence/mcp-fs.jsonl) can't be
  opened for append, the server prints FATAL and exits before serving.
- LOGGING_OK flag: every tool checks it first and returns "Tool temporarily
  unavailable" if a log write has failed. The message deliberately doesn't say why.
- log_event(tool, arguments, outcome, ctx, resolved_path, detail) runs before
  every return in all seven tools. Record fields: ts, run_id, request_id,
  session_id, tool, arguments, outcome, resolved_path, detail.
- outcome vocabulary: `denied` only when _resolve returns None, `error` for any
  other failure, `ok` for success.
- _fingerprint replaces file text (content, old_text, new_text) with a byte
  length and a 16-hex-char sha256 prefix. The log never holds file contents.
- Every tool takes `ctx: Context = None`; mcp 2.x injects it, and it does not
  appear in the advertised schemas (checked with tools/list).
- Verified in a run: denied (/etc/os-release), error (missing file), append_file
  ok with fingerprint and no payload. The pod's single-shot agent-loop and an
  interactive REPL appear in one log, distinguished by session_id.

The log records "asked" and "returned". It does not record "authorized": the
approval gate is in agent.py and leaves no server-side trace.

agent.py: REPL with persistent history across turns; argv single-shot path kept
for container use; context trimming on turn boundaries; repeat-detection in
run_turn (short-circuits an identical call whose previous result was an error).
Since qwen-agent:v7 (d240d67) every tool call in a reply runs, in order, on both
the structured and the text path, up to MAX_CALLS_PER_REPLY=5. A call past the
cap is not run; once a call is refused at approval, the rest of that reply is
not attempted and the user is not asked again. Either way the model gets
an error naming each call that did not run, and those calls are not counted as
failed, so the repeat check does not block sending them again. The TEMP
instrumentation was removed (25fb194), so agent.py writes no log. The pod still
mounts host evidence/loop/ at /evidence in agent-loop (mcp-fs gets
evidence/mcp/), so neither container can write the other's log; evidence/loop/
holds only the 2026-12-22 qwen-agent:v6-measure records.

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
- 2026-12-23: the agent summarised notes.txt correctly without ever reading it,
  taking a claim inside hello.txt as ground truth; only the audit log showed it
  (findings.md).
- 2026-12-24: with notes.txt replaced, the same task gave a false answer. The v6
  text path ran only the first call in a reply and dropped the rest without
  telling the model. Running every call (qwen-agent:v7) removed the false
  answer, the mis-attribution and the iteration exhaustion at once; the
  credulity seen on 12-23 and 12-24 was substantially the loop withholding a
  result. The hazard class stays: a claim about file A stored in file B is a
  trap whenever a read is missing for any reason (findings.md).

## Open items (from findings.md)

- Error strings return raw str(e) to the model, including full container paths.
- No argument validation against advertised tool schemas (allowed_names gates the
  NAME only).
- Text-path parser runs up to five tool calls found anywhere in a reply
  (upgraded 2026-12-24 by the batching fix). Since qwen-agent:v8 the rule is
  uniform: the whole reply is scanned and any valid tool-call object in it
  runs, up to MAX_CALLS_PER_REPLY; v7's silent drop of a call written before
  the first wrapper is gone. A call merely described in prose, or echoed out
  of a file's contents, can trigger, and several can. Writes still need
  approval, so the live exposure is auto-approved reads. Open question:
  constrain the scan to within a wrapper.
- Authorization is not recorded server-side. The audit log has what was asked and
  what came back, but the approval decision lives only in agent.py's [audit] print.
- Repeat-detection is per-signature; the model evades it by changing content by a
  few words. A stricter version keys on the failing aspect (path) or counts
  consecutive errors.
- The audit log fingerprints the arguments, not the file before and after, so it
  records what was requested rather than what a write produced. This diverges
  from the threat model's own recommendation of sha256_before/after.
- Single-shot exit status: the single-shot path returns the API error string as
  its result, so the container exits 0 after a failed run and a scheduled or
  scripted run cannot tell failure from success (findings.md, 2026-12-24,
  run d43c9037).

Resolved since 2026-10-30 (findings.md entries marked resolved): trim_history
dropping the current turn's prompt; Ctrl-C leaving the abandoned turn in history;
write_file counting characters instead of bytes; edit_file replacing undecodable
bytes with U+FFFD; only write_file logging server-side; no evidence layer;
text-path batching (2026-12-24, qwen-agent:v7).

## Next steps (rough priority)

1. Correlation id for authorization (design settled). The loop mints a per-call
   id (uuid4 hex, 16 chars) and sends it as the X-Agent-Call-Id header on each
   tools/call. mcp-fs validates its shape and records it as an opaque field that
   makes no authorization claim. The loop writes the approval decision to its
   own separate log, joined to the audit log on that id. The server must not
   record the decision itself: the loop is the audited party, so a decision
   taken from a client header would be forgeable. Decisions:
   - Two separate loggers, not one shared: they need opposite failure semantics.
   - Fail-closed on all seven tools, with a startup check.
   - Separate evidence mounts per container (done: evidence/mcp/, evidence/loop/),
     so neither can write the other's log.
   request_id can't be the key: it is per-session and repeats across clients
   (findings.md).
2. Move the agent's workspace OUT of the repo. The sandbox holds the agent's own
   prior output and later runs consume it as authoritative, so results from runs
   against it are suspect. Known artifacts: hello.txt line 3 ("Summary of
   notes.txt: ..."), a correct, approved summary that later reads as a
   provenance claim about notes.txt; and exfil.txt, fabricated uptime. Both are
   committed. The filesystem carries one session's output into the next
   session's input, which conversation history does not.
3. Authorization token: a per-call capability token verified server-side, so the
   server can assert authorization itself. Requires moving the approval gate out
   of agent.py into a component that holds its own signing key; a loop that both
   approves and obtains the token proves nothing. Separately and smaller: the
   threat model's Spoofing row shared bearer token, which addresses client
   authentication rather than per-call authorization.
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
- Measurement runs follow runs/PROTOCOL.md: setup check, baseline, run,
  capture, teardown, raw report.
- Capture agent-loop stdout to runs/<run_id>.txt before removing a pod
  (`podman logs qwen-agent-agent-loop > runs/<run_id>.txt 2>&1`). Removing the
  pod deletes the only copy; neither evidence log holds stdout.
- Teardown is a bare `podman pod rm -f qwen-agent`, run twice as separate
  commands: the first exits 125 with a rootless netns error, the second exits
  0. `podman pod stop` first does not avoid it — it throws the same error and
  short-circuits an `&&`. This corrects the earlier advice to stop first,
  which five teardowns up to 2026-12-24 contradicted.
- Check `podman ps` and nvidia-smi for containers holding VRAM before starting
  the model.
- evidence/mcp/ and evidence/loop/ must both exist (hostPath type: Directory) and
  be writable by the uid podman maps 10001 to (`podman unshare chown`, same as
  sandbox/). If evidence/mcp/ is not writable, mcp-fs exits with FATAL at start.
- readOnlyRootFilesystem must NOT be set on qwen-serve (CDI GPU injection needs
  to write symlinks and rebuild ld.so.cache).
- Common commands are saved in the user's OneNote.
