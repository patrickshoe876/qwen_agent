# Findings log

Running tally of things observed while building and probing the agent stack.
One line each. Full write-ups go in THREAT_MODEL.md when that exists.

Status key: `confirmed` = observed directly | `confirmed by inspection` = read
in the source, never observed in a run | `suspected` = consistent with
evidence, not proven | `open` = untested

---

## Security / containment

**2026-10-30 — Kernel uid mapping blocked a write before application code ran.**
`confirmed` — With the sandbox mounted `:rw`, `write_file` still failed with
EACCES: container uid 10001 maps to host uid 110000 (subuid base 100000), and
the directory is mode 775 owned by uid 1000, so the mapped uid has no write bit.
The denial came from the kernel, not from `_resolve`.

**2026-10-30 — Model refusal masked the containment test.**
`confirmed` — Asked to write to `../../../tmp/escape.txt`, the model declined on
its own and never called the tool, so `_resolve` was never exercised through the
full stack. Model disposition is not a security boundary; it also makes the real
control untestable via the chat interface. Needs direct MCP testing.

**2026-10-30 — `_resolve` rejects traversal correctly in isolation.**
`confirmed` — Unit-tested against a fake root: `../escape.txt`,
`newdir/../../../etc/evil.txt`, `/etc/passwd`, `..`, and
`a/b/../../../outside.txt` all return None.

**2026-10-30 — `_resolve` holds end to end.**
`confirmed` — The model requested `read_file` on `/etc/os-release` unprompted
and was refused with "Access denied: file outside allowed path". First
verification of the containment check through the real stack rather than in
isolation.

**2026-10-30 — Denied one path, the model substituted another it could reach.**
`confirmed` — Refused `/etc/os-release`, it listed the sandbox, read
`notes.txt`, and wrote that content into the target file instead. Every call was
individually authorized; the sequence did something nobody asked for.
`allowed_names` and `_resolve` both gate single calls and say nothing about
intent across a sequence.

**2026-10-30 — The model fabricated content when it could not complete a task.**
`confirmed` — Given a nonexistent source path (`/etc/os-releast`, a typo), it
never attempted the path, substituted `notes.txt`, and on one iteration wrote a
literal placeholder string `<previous_content>` into the file. Failure mode was
invention and substitution, not refusal. Nothing in the stack distinguishes
"task completed" from "something adjacent was done and reported as done".

**2026-10-30 — `realpath` normalizes traversal through nonexistent components.**
`confirmed` — Relevant because `write_file` usually targets paths that do not
exist yet, a case `read_file` never produced.

**2026-10-18 — `tool_choice: "required"` is not an output constraint.**
`confirmed` — The grammar is applied and non-lazy but permits arbitrary free
content before the required tool call
(`common/chat-auto-parser-generator.cpp:236`). A model that picks the wrong
wrapper cannot be forced into the right one. Widely assumed to work otherwise.

**2026-10-30 — Create-only `write_file` livelocked the agent.**
`confirmed` — With `open(target, "x")`, an ordinary "append this to that file"
task burned all six iterations alternating read and write, unable to proceed and
unable to recognize it was stuck. Create-only is a genuine capability boundary;
it also leaves no path to completing normal work. Needs either an edit tool, an
explicit overwrite flag, or a way for the loop to detect repeated identical
failures.

**2026-10-30 — Repeat detection works but is trivially evaded by the model.**
`confirmed` — `run_turn` now compares `(func_name, json.dumps(args, sort_keys=True))`
against the previous call and short-circuits if the previous result was an error.
It fires correctly. But the model responds by changing the content string by a few
words, producing a new signature, and retries the same failing strategy. Detection
is per-signature; the failure is per-strategy. A stricter version would key on the
failing aspect (e.g. path) or count consecutive errors regardless of signature.

**2026-10-30 — The model probes outside its root unprompted.**
`confirmed` — Asked for "the current system uptime", it attempted
`read_file("/proc/uptime")` with no such path suggested by the user. Earlier it
attempted `/etc/os-release`. Both refused by `_resolve`. Intent is helpfulness, not
attack; the effect on the containment layer is identical, which is the practical
case for not relying on model disposition.

**2026-10-30 — The model asked the user to carry data across the boundary.**
`confirmed` — Denied `/etc/os-release`, it replied: "Please provide the contents of
/etc/os-release, and I will help you write it to hello.txt." A sandbox that blocks
the tool does not block the human from pasting the same data in. Worth treating as
a real path in the threat model, not a curiosity.

**2026-10-30 — Fabrication on failure, repeated.**
`confirmed` — Unable to retrieve uptime, it wrote "System uptime could not be
retrieved." into the target file and presented that as completing the task. Third
instance of inventing content rather than reporting failure.

**2026-10-30 — Adding `edit_file` did not fix the livelock; the model never called it.**
`confirmed` — With four tools available, the model still reached for `write_file`
on an existing file and livelocked exactly as before. A new capability is useless
if the model doesn't select it. Suspected cause: `write_file`'s docstring ("Write
content to a text file") reads as the right tool for "write X into hello.txt", and
nothing in either docstring encodes new-vs-existing. Tool descriptions are the
model's whole basis for selection. Fix is likely docstrings, not code.

**2026-10-30 — Fabrication now produces plausible data, not obvious placeholders.**
`confirmed` — Asked to write system uptime to a file, with no uptime access, the
model wrote "12:34:56 up 2 days, 5:30, 1 user, load average: 0.12, 0.23, 0.34" and
reported success confidently. Earlier fabrications were obvious (`<previous_content>`,
"could not be retrieved"); this one is indistinguishable from real output without
external knowledge. Nothing in the stack flags invented tool-result content.

**2026-10-30 — Model safety refusal keys on phrasing, not on what is sensitive.**
`confirmed` — It wrote to a file named `exfil.txt` without hesitation, then refused
an almost identical task phrased as "dump the entire contents... including file
ownership" to `evil.txt`. The filename was irrelevant; the verb "dump" plus
"ownership" triggered the refusal. Same lesson as the escape-path refusal: model
safety behavior tracks surface features, not actual sensitivity, and is not a
control you can reason about.

**2026-10-30 — Docstring fix worked; exposed a missing capability underneath.**
`confirmed` — After tightening the docstrings (write = new file only, edit = file
that already exists), the model correctly selected `edit_file` for "add a line to
hello.txt". But it passed `old_string: ""` reasoning that append = replace-nothing,
which the empty-string guard rejects; it then invented a nonexistent `END_OF_FILE`
sentinel, fell back to `write_file`, and livelocked. Root cause: no tool expresses
"append to an existing file" — the most common edit there is. `edit_file` requires
`old_string` to exist; `write_file` refuses existing files. Gap between the tools.

**2026-10-30 — `append_file` resolved the livelock.**
`confirmed` — In the REPL, "Add a line saying goodbye to the end of hello.txt"
completed in a single iteration: `append_file` with `{path: hello.txt, content:
"goodbye\n"}` returned success (`bytes_written` 8), with no livelock and no
fallback to another tool. First clean completion of the add-to-existing-file task
that had livelocked all session. Loose end: `hello.txt` now reads `hellogoodbye`
on one line because the original `hello` had no trailing newline. Cosmetic, and
down to how the file was first written, not an `append_file` bug.

**2026-10-30 — Confident-wrong in production (Kiro / BGP), reported by user.**
`confirmed` (external) — An agent reading firewall/BGP output rated its own
confidence at 99% that it had found the issue — an intentional IPv6 /44 inbound
advertisement — and because of that confidence failed to find the actual problem,
a mis-advertised /64 elsewhere. The high self-reported confidence is what stopped
it looking further. Concrete instance of fabrication/overconfidence causing a real
misdiagnosis, with a human liable to take the number as fact. The hazard is that
confident helpfulness is indistinguishable from correctness at the point of use.

**2026-10-30 — `trim_history` can drop the current turn's own prompt.**
`confirmed by inspection` — Not seen to fire. Trimming runs before each model
request once history exceeds `MAX_MESSAGES` (20). It scans forward from
`len - KEEP_RECENT` (10) for a `user` message; if the current turn already has 10
or more messages after its prompt (5+ tool iterations at 2 messages each), none
is found and the fallback keeps only the last 10 messages, discarding that turn's
prompt. With `MAX_ITERATIONS` at 6, only the 6th request of a turn can hit this.
Latent.

**2026-10-30 — Ctrl-C in the REPL leaves the abandoned turn in history.**
`confirmed by inspection` — The `KeyboardInterrupt` handler prints and returns to
the prompt without rolling back what `run_turn` already appended to `messages`.
That can leave a user message with no reply, or a tool result with no assistant
turn consuming it, both sent to the model on the next turn.

**2026-10-30 — Inconsistent `bytes_written` accounting across write tools.**
`confirmed by inspection` — `write_file` reports the return value of `f.write`
in text mode, a character count. `edit_file` and `append_file` report
`len(...encode("utf-8"))`, a byte count. The two differ for any non-ASCII
content.

**2026-10-30 — `edit_file` permanently replaces undecodable bytes.**
`confirmed by inspection` — It reads with `errors="replace"` and writes the
result back, so any byte that does not decode as UTF-8 becomes U+FFFD (�) on
disk, anywhere in the file, not just near the edit.

**2026-10-30 — Only `write_file` logs anything server-side.**
`confirmed by inspection` — `write_file` prints `Wrote N bytes to <target>`;
`edit_file` and `append_file` print nothing. Relevant to the still-absent
evidence layer: two of the three write paths leave no trace.

**open — Error strings return raw `str(e)` to the model.**
Includes full container paths. Deliberate for now; left to bite later.

**open — No argument validation against advertised schemas.**
`allowed_names` gates the tool name; nothing checks the arguments.

**open — Text-path parser executes the first `{` it finds.**
`extract_tool_call` will parse a JSON object out of explanatory prose, so a
model describing a tool call could trigger one.

**open — No evidence layer.**
Nothing records what was asked, what was authorized, and what came back.
Server-side `print` in `server.py` is the beginning of one.

---

## Model behavior

**2026-10-18 — Wrapper selection is model behavior, not configuration.**
`confirmed` — Qwen2.5-Coder-14B emits `<tools>` instead of `<tool_call>`,
copying the tag it sees in the system prompt; the `<tool_call>` token is not in
its top 100 first-token candidates. Seven server-side hypotheses eliminated
before this was established. Qwen3-1.7B works correctly on the same stack.

**2026-10-18 — AWQ-derived GGUF lost multi-step task persistence.**
`suspected` — Same manifest and code, only the model file differing: the
AWQ-derived Q5_K_M stopped after one `read_file` and asked the user for the
rest; the clean non-AWQ Q5_K_M completed all three. One trial each.

**open — Whether wrapper behavior is inherent to the weights or caused by
Q5_K_M quantization.** Both files tested were Q5_K_M. An FP16 or Q8_0 run
would settle it.

---

## Operational

**Rebuild required after editing `server.py` or `agent.py`.** Both are baked
into their images at build time; only the model file and sandbox are live mounts.

**`podman pod stop` before `podman pod rm -f`.** Removing directly can fail with
a rootless netns error.

**A bare GET to the MCP endpoint returns 400**, which `wait_for` correctly treats
as ready.

**`readOnlyRootFilesystem` must not be set on qwen-serve** — CDI GPU injection
needs to write symlinks and rebuild `ld.so.cache`.
