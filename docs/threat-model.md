# Threat Model — Local AI Agent

A STRIDE threat model of a hand-built MCP server and agent loop, written
against the Threat Modeling Manifesto's four questions. The system under
assessment is described in [the repository README](../README.md).

## What are we working on?

The project I am working on is a home use AI agent. As part of this
project I want to treat the LLM or the model as the untrusted piece of
the equation. I want to study how the model behaves and understand how I
can constrain it to the furthest degree while also making it useful.
This project will evolve over time so the threat model will need to be
revisited as further capabilities are added.

The agent uses a hand coded MCP Server and Agent loop running rootless
Podman. The containers are using Calico network policies with default
deny on ingress. The entire system is sandboxed so that it doesn’t run
locally, other than the containers themselves. The MCP Server defines
several capabilities for the agent including:

1.  list_directory - Returns {"files": \[...\]} on success, or {"error":
    "..."} if the path is outside the sandbox or cannot be listed.
    Errors are returned as data rather than raised so the client always
    gets a well-formed tool result.

2.  read_file - Returns up to max_lines lines (default 200) starting at
    start_line (1-based), and at most about 16KB of text per call. If
    there is more, the result includes "next_start_line"; call again
    with that value to continue. Each line is shown as
    "\<number\>\<TAB\>\<text\>". The numbers are for reference only:
    never include them in edit_file's old_text. Returns
    {"content","start_line", "end_line", optionally "next_start_line"}
    or {"error": "..."}.

3.  grep - Search file contents for text. Returns matching lines as
    "path:line: text".

4.  find_files - Find files by name. Returns {"files": \[...\]} as paths
    relative to the root.

5.  write_file - Create a text file with the given content (up to 16KB).
    Refuses to replace an existing file unless overwrite is true. To
    change part of an existing file, use edit_file instead. The parent
    directory must already exist. Returns {"written": path, "bytes": n}
    or {"error": "..."}.

6.  edit_file - Replace one exact piece of text in an existing file.
    old_text must appear in the file exactly once; include enough
    surrounding lines to make it unique. The file must be UTF-8 text up
    to 1MB. Returns {"edited": path, "bytes": n} or {"error": "..."}.

The agent loop itself iterates a maximum number of six times until it
produces a result of either a tool call or a query. It will fetch the
tools offered by the MCP server and will automatically run the read
only, grep, and search tools. It will prompt for permission before
running any write or edit operations. Additionally if a new tool is
added to the MCP server but is not defined in the agent loop it will
also prompt for permission before running that tool. It will
automatically deny anything not listed in the MCP tool server. The agent
loop also trims the message history if necessary to keep the relevant
information in the context window. The agent loop and MCP server were
designed to be model agnostic so the user can switch in any model they
want. I tested this with a Qwen2.5-Coder-14B at Q5_K_M quantization. I
also swapped in other models as part of our troubleshooting and to
confirm my findings.

**Figure 1 — Data flow diagram**

<img src="./dfd.png" width="620" alt="Data flow diagram: user, agent loop, llama.cpp server, MCP filesystem server and sandbox files, with four numbered trust boundaries" />

## Assumptions

This threat modeling activity was done with a few assumptions in mind.
The assumption is made that this is being run only on my home machine,
and that the container runtime holds. I am operating under the
assumption the host is not compromised and that I can trust the code I
wrote. The only part of this that I am treating as untrusted is the
model itself.

## What can go wrong?

| **STRIDE Category**        | **Component / Boundary**                            | **Specific Threat Scenario**                                                                                                                                                                                                           |
|----------------------------|-----------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Spoofing**               | Agent Loop ↔ Custom MCP Server                      | Another local process or rogue container on the Podman/Calico network connects to the MCP server socket/port, or a malicious MCP endpoint impersonates my server.                                                                      |
| **Spoofing**               | Llama.cpp server                                    | Another user who is not me can just pick this up and run it if they were to gain access to my machine.                                                                                                                                 |
| **Tampering**              | File Contents → Agent Context (read, grep, search)  | Indirect Prompt Injection: A scanned config, log, or repo file contains hidden instructions telling the model to alter a sensitive file (e.g., ~/.ssh/authorized_keys, crontab, .env) on a subsequent turn.                            |
| **Tampering**              | MCP Filesystem Tools → Host/Mounted Volumes         | Path Traversal / Symlink Escape: Model passes ../../ or follows a symlink inside a mounted workspace to read or overwrite unintended files on the host mount.                                                                          |
| **Tampering**              | Agent loop Human Approval                           | The approval prompt shows something other than the real change, the human approves based on a false inference.                                                                                                                         |
| **Repudiation**            | Agent Loop ↔ MCP Tool Calls & Approvals             | Inability to trace which file content or turn triggered a specific write/edit request, or whether a modification was explicitly approved by you.                                                                                       |
| **Information Disclosure** | read_file / grep → Model Context → Logs / Output    | Auto-approved read tools ingest secrets (.env, API keys, private keys, KeePass/shadow files) into the context window, or grep acts as an oracle over sensitive files.                                                                  |
| **Information Disclosure** | Agent Context / Error Messages                      | Verbose stack traces or oversized grep matches leak directory structures or sensitive snippets into history trimming/logs.                                                                                                             |
| **Information Disclosure** | MCP Filesystem Tools                                | Arguments that pass the name check but abuse the tool. Path traversal in a read_file argument.                                                                                                                                         |
| **Denial of Service**      | Agent Loop (6-Turn Cap & Context Window)            | Context Exhaustion / Regex DoS: Pathological regex in grep (ReDoS), massive directory trees in list/search, or 6 turns of max-chunk reads crowd out the system prompt and degrade 16GB VRAM inference.                                 |
| **Denial of Service**      | Llama.cpp to Agent loop                             | tool_choice: “required” doesn’t constrain output when used with the Qwen coder model. It emits unconstrained context ahead of the required call, runs to max_tokens with finish_reason: length, burns the turn and the context budget. |
| **Elevation of Privilege** | Write/Edit Approval Gate → Host / Container Configs | Approval Fatigue / Config-to-Exec Pivot: Even without a shell tool, editing a startup script, systemd unit, Dockerfile, Git hook, or app source file turns a "file edit" into code execution the next time you run it.                 |
| **Elevation of Privilege** | Agent Loop                                          | Model requests a tool outside the allowlist, or that does not exist.                                                                                                                                                                   |

## What are we going to do about it?

| **STRIDE Category**        | **Specific Threat Scenario**                                                                                                                                                                                                           | **Existing Controls**                                                                                                                         | **Residual Risk & Recommended Mitigations**                                                                                                                                                                                                   |
|----------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| **Spoofing**               | Another local process or rogue container on the Podman/Calico network connects to the MCP server socket/port, or a malicious MCP endpoint impersonates my server.                                                                      | Rootless Podman isolation; Calico default-deny ingress.                                                                                       | Low. Use stdio transport over local pipes rather than TCP if co-located; if over TCP/Unix socket, enforce mutual auth/shared bearer token and verify Calico egress rules allow only the inference host and MCP peer.                          |
|                            | Another user who is not me can just pick this up and run it if they were to gain access to my machine.                                                                                                                                 | None if done locally, SSH to the machine is cert based only.                                                                                  | Low. User would have to be physically in front of machine. Implement some type of authentication to the entire agent loop.                                                                                                                    |
| **Tampering**              | Indirect Prompt Injection: A scanned config, log, or repo file contains hidden instructions telling the model to alter a sensitive file (e.g., ~/.ssh/authorized_keys, crontab, .env) on a subsequent turn.                            | Human approval prompt before write_file / edit_file; no code execution.                                                                       | Medium-High. Wrap all tool outputs in explicit untrusted-data delimiters (e.g., \<file_content\>), and display the exact unified diff and canonical target path in the approval prompt so you don't rubber-stamp a poisoned edit.             |
|                            | Path Traversal / Symlink Escape: Model passes ../../ or follows a symlink inside a mounted workspace to read or overwrite unintended files on the host mount.                                                                          | Rootless UID/GID mapping; byte/line size caps.                                                                                                | Medium. In my custom MCP server, resolve every path with os.path.realpath() (or Path.resolve()) after joining and assert it stays inside an explicit ALLOWED_ROOTS allowlist; block symlink traversal.                                        |
|                            | The approval prompt shows something other than the real change, the human approves based on a false inference.                                                                                                                         | Human approval before write/edit ops.                                                                                                         | Medium. Render the canonical resolved path and a unified diff computed by the MCP, never text from the model.                                                                                                                                 |
| **Repudiation**            | Inability to trace which file content or turn triggered a specific write/edit request, or whether a modification was explicitly approved by you.                                                                                       | Interactive terminal approval gate on writes/edits. Append-only JSONL audit log in mcp-fs (built 2026-12-22) recording ts, run_id, request_id, session_id, tool, fingerprinted arguments, outcome, resolved_path and detail, on a mount the agent cannot reach. | Low-Medium. The log records what was asked and what came back, not what was authorized. Do NOT have the server write an approved=true/false field taken from a client-supplied header: the loop is the audited party, so a forgeable field that reads as an authorization record is worse than no field at all. Instead mint a per-call correlation id in the loop, send it as a header, have the server record it as an opaque label it makes no claim about, and log the approval decision in the approver's own log under the same id. Join the two, and treat a server record with no matching approver record as the alarm condition. A per-call capability token, verified server-side, is what would later let the server assert authorization itself. Separately: the log fingerprints the arguments, not the file before and after, so it does not evidence what a write produced. |
| **Information Disclosure** | Auto-approved read tools ingest secrets (.env, API keys, private keys, KeePass/shadow files) into the context window, or grep acts as an oracle over sensitive files.                                                                  | Auto-approved read-only tools (read, grep, list, search) have no confirmation gate; local-only 5060 Ti inference prevents cloud exfiltration. | Medium. Add a denylist/glob filter in the MCP server blocking .env, \*.pem, \*.key, \*secret\*, .git/config, and credentials paths before reading; redact high-entropy secret patterns in tool responses.                                     |
|                            | Verbose stack traces or oversized grep matches leak directory structures or sensitive snippets into history trimming/logs.                                                                                                             | Byte/chunk read limits; 6-turn cap; history trimming.                                                                                         | Low. Sanitize MCP exception strings before returning them to the model (return generic Permission denied or Path outside allowed root instead of full host tracebacks).                                                                       |
|                            | Arguments that pass the name check but abuse the tool. Path traversal in a read_file argument.                                                                                                                                         | Realpath validation, size caps.                                                                                                               | Medium. Validate arguments against the advertised JSON schema before dispatch (types, required fields, and path shape) so the gate checks what is being asked, not just the tool.                                                             |
| **Denial of Service**      | Context Exhaustion / Regex DoS: Pathological regex in grep (ReDoS), massive directory trees in list/search, or 6 turns of max-chunk reads crowd out the system prompt and degrade 16GB VRAM inference.                                 | 6-turn hard cap; per-read/write size limits; history trimming.                                                                                | Low-Medium. Enforce wall-clock timeouts and result-count caps on grep/search/list, reject non-linear regexes (or use ripgrep with --max-filesize and --timeout), and keep my system prompt pinned during history trimming.                    |
|                            | tool_choice: “required” doesn’t constrain output when used with the Qwen coder model. It emits unconstrained context ahead of the required call, runs to max_tokens with finish_reason: length, burns the turn and the context budget. | 6-turn cap bounds the damage.                                                                                                                 | Low-Medium. Treat finish_reason: length with no tool call as a hard failure and abort the turn rather than retry.                                                                                                                             |
| **Elevation of Privilege** | Approval Fatigue / Config-to-Exec Pivot: Even without a shell tool, editing a startup script, systemd unit, Dockerfile, Git hook, or app source file turns a "file edit" into code execution the next time you run it.                 | No shell/exec tool; human confirmation on write/edit; rootless Podman.                                                                        | Medium. Maintain a protected file-pattern list in the MCP server (.bashrc, .zshrc, .git/hooks/\*, \*.service, Dockerfile, docker-compose\*, \*.py) that either hard-blocks writes or triggers a high-friction warning banner during approval. |
|                            | Model requests a tool outside the allowlist, or that does not exist.                                                                                                                                                                   | Allowed-names gate between parse and dispatch.                                                                                                | Low. Same as argument abuse above.                                                                                                                                                                                                            |

## Did we do a good enough job?

- Has the DFD been referenced since it was created?

  - Yes it was absolutely necessary in creating this threat model.

- Did the STRIDE model uncover any new design issues or concerns that
  had not been previously addressed or thought of?

  - I wouldn’t necessarily say they weren’t thought of but it definitely
    bubbled some up to the surface that are worth addressing such as the
    lack of authentication to something I’m treated as untrusted.
    Additionally the approval fatigue was one that I thought of
    initially but still don’t have a solid answer for.

- Did the treatments in the “What are we going to do about it” section
  adequately address the issues identified?

  - I feel they do, especially for such a small project. But some of the
    implementations will take more time than can be reasonably justified
    at this phase of the project.

- Have additional issues been found after this threat model?

  - Yes, the initial pass only took into account the infrastructure
    whilst leaving out concerns with the model so the document was
    revised to take into account the models potential issues.
