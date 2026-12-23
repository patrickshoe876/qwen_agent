"""Minimal MCP filesystem server.

Exposes a small set of filesystem tools to an MCP client over streamable HTTP:
read-only ones (list_directory, read_file, grep, find_files) and optional write
ones (write_file, edit_file, append_file). Every path is confined to a single allowed root
so the agent can never reach outside its sandbox.
"""
from datetime import datetime, timezone
import hashlib
import json
from mcp.server.mcpserver import MCPServer, Context
import os
import re
import sys
import tempfile
import time
import uuid

# The MCP server instance. Tools are registered at the bottom of this file,
# and only the ones named in ENABLED_TOOLS are advertised to clients.
mcp = MCPServer("filesystem")

# Setting where the audit records go. One JSON obejct per line, appended to the end of file.
#/evidence is a separate mount outside ALLOWED_ROOT, so no tool can reach it.
EVIDENCE_PATH = os.environ.get("EVIDENCE_PATH", "/evidence/mcp-fs.jsonl")

#Each process gets one id. Every record is grouped froma  single server run.
RUN_ID = uuid.uuid4().hex

#Check to see if log file is writable before anything can happen.
#If the log file is not writable then exit.
try:
    with open(EVIDENCE_PATH, "a"):
        pass
except OSError as e:
    print(f"FATAL: audit log unavailable, refusing to start - cannot write to {EVIDENCE_PATH}: {e}", file=sys.stderr)
    sys.exit(1)
#after check has passed set LOGGING_OK for future use
LOGGING_OK = True

# Stand-in for file text in an audit record. The write tools take whole file
# contents as arguments (content, old_text, new_text, up to 16 KiB each), and
# logging them raw would turn the log into a second copy of everything the
# agent writes, on every outcome, denials included. A byte length and a short
# sha256 say what was sent and let it be matched against the file on disk,
# without the log carrying the text itself.
#str() covers a non-string value, so building the record can never be what makes a tool fail.
def _fingerprint(name, value):
    data = (value if isinstance(value, str) else str(value)).encode("utf-8", "replace")
    return {f"{name}_len": len(data), f"{name}_sha256": hashlib.sha256(data).hexdigest()[:16]}

# Actual logging function.
def log_event(tool, arguments, outcome, ctx=None, resolved_path=None, detail=None):
    """This logging function appends one record to the log. If it fails it sets the
    flag to indicate the failure."""
    global LOGGING_OK
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "run_id": RUN_ID,
        "request_id": ctx.request_id if ctx else None,
        "session_id": ctx.headers.get("mcp-session-id") if ctx and ctx.headers else None,
        "tool": tool,
        "arguments": arguments,
        "outcome": outcome,
        "resolved_path": resolved_path,
        "detail": detail,
    }
    try:
        with open(EVIDENCE_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, default=str) + "\n")
    except Exception as e:
        LOGGING_OK = False
        print(f"FATAL: audit write failed, tools will refuse - {EVIDENCE_PATH}: {e}", file=sys.stderr)

# Sandbox root. Every tool path is resolved relative to (and confined within)
# this directory. Defaults to the current working directory; override with the
# AGENT_ROOT env var. realpath() collapses symlinks/./.. so the stored root is
# canonical and comparisons below are reliable.
ALLOWED_ROOT = os.path.realpath(os.environ.get("AGENT_ROOT", os.getcwd()))

# Size limits, in bytes (about 4 characters per token, so 16 KiB is roughly 4k
# tokens). Reads and edits are capped so a result always fits the model's context.
MAX_READ_BYTES = 16 * 1024    # most text one read_file / grep call returns
MAX_WRITE_BYTES = 16 * 1024   # most content one write_file call accepts
MAX_FILE_BYTES = 1024 * 1024  # largest file read_file, grep and edit_file will open

# Search limits. They bound how much work and output one call can cause.
MAX_GREP_RESULTS = 200
MAX_FIND_RESULTS = 200
MAX_FILES_SCANNED = 5000
SEARCH_TIME_BUDGET = 5.0      # seconds
MAX_PATTERN_LEN = 200
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv"}

# Which tools to advertise. Anything not listed here is never registered, so the
# model cannot see or call it. The default is read-only tools; write tools are
# OFF unless named explicitly, e.g.
#   ENABLED_TOOLS=list_directory,read_file,grep,find_files,write_file,edit_file,append_file
# Note this is a software switch; the real guard for writes is also mounting
# the data directory read-only unless writes are intended.
ENABLED_TOOLS = {
    t.strip()
    for t in os.environ.get("ENABLED_TOOLS", "list_directory,read_file,grep,find_files").split(",")
    if t.strip()
}

def _resolve(path):
    """Resolve `path` against the sandbox root and reject anything outside it.

    Joins the caller-supplied path onto ALLOWED_ROOT and canonicalizes the
    result. realpath() also follows symlinks, so a link pointing out of the
    sandbox is caught here too. Returns the safe absolute path, or None if the
    target escapes the root (used by callers to deny access).
    """
    target = os.path.realpath(os.path.join(ALLOWED_ROOT, path))
    # Accept the root itself, or any path that sits strictly beneath it.
    # The `+ os.sep` guard prevents a sibling like "/root_evil" from matching
    # a root of "/root" via a plain startswith check.
    if target != ALLOWED_ROOT and not target.startswith(ALLOWED_ROOT + os.sep):
        return None
    return target

def list_directory(path: str = ".", ctx: Context = None) -> dict:
    """List the files and folders in a directory (defaults to the sandbox root).

    Returns {"files": [...]} on success, or {"error": "..."} if the path is
    outside the sandbox or cannot be listed. Errors are returned as data rather
    than raised so the client always gets a well-formed tool result.
    """
    # No audit record, no action. Same refusal as read_file.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    args = {"path": path}
    target = _resolve(path)
    if target is None:
        log_event("list_directory", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}
    try:
        files = os.listdir(target)
        log_event("list_directory", args, "ok", ctx=ctx, resolved_path=target)
        return {"files": files}
    except Exception as e:
        log_event("list_directory", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}


def _looks_binary(target):
    """True if the file's first 8 KiB contains a NUL byte (a reliable binary sign)."""
    with open(target, "rb") as f:
        return b"\0" in f.read(8192)


def read_file(path: str, start_line: int = 1, max_lines: int = 200, ctx: Context = None) -> dict:
    """Read part of a text file, with line numbers.

    Returns up to max_lines lines (default 200) starting at start_line
    (1-based), and at most about 16KB of text per call. If there is more, the
    result includes "next_start_line"; call again with that value to continue.
    Each line is shown as "<number><TAB><text>". The numbers are for reference
    only: never include them in edit_file's old_text.
    Returns {"content", "start_line", "end_line", optionally "next_start_line"}
    or {"error": "..."}.
    """
    #print(f"[ctx-test] request_id={ctx.request_id if ctx else None} headers={dict(ctx.headers) if ctx and ctx.headers else None}", flush=True)
    # No audit record, no action. If the log went away mid-run, refuse rather
    # than act unobserved. The message is deliberately vague: the model has no
    # use for the real reason, and it does not need to learn a log exists.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    args = {"path": path, "start_line": start_line, "max_lines": max_lines}
    target = _resolve(path)
    if target is None:
        log_event("read_file", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: file outside allowed path"}
    try:
        if os.path.isdir(target):
            log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail="is_directory")
            return {"error": "Path is a directory; use list_directory"}
        if not os.path.exists(target):
            log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail="doesnt_exist")
            return {"error": "File does not exist"}
        if not os.path.isfile(target):
            log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail="not_a_file")
            return {"error": "Not a regular file"}
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail=f"too_large:{size}")
            return {"error": f"File too large: {size} bytes (limit is {MAX_FILE_BYTES} bytes). Use grep to find the part you need."}
        if _looks_binary(target):
            log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail="binary_file")
            return {"error": "File looks binary; refusing to read"}

        start_line = max(1, int(start_line))
        max_lines = max(1, min(int(max_lines), 2000))

        out, used, next_line = [], 0, None
        first = last = None
        # errors="replace" keeps the read from crashing on non-UTF-8 bytes.
        with open(target, "r", encoding="utf-8", errors="replace") as f:
            for n, line in enumerate(f, start=1):
                if n < start_line:
                    continue
                if len(out) >= max_lines:
                    next_line = n
                    break
                text = line.rstrip("\r\n")
                rendered = f"{n}\t{text}"
                cost = len(rendered.encode("utf-8")) + 1
                if used + cost > MAX_READ_BYTES:
                    if out:
                        next_line = n
                        break
                    # One line alone is bigger than the whole budget: keep what fits.
                    rendered = rendered.encode("utf-8")[:MAX_READ_BYTES].decode("utf-8", "ignore") + " [line truncated]"
                    cost = MAX_READ_BYTES
                out.append(rendered)
                used += cost
                first = n if first is None else first
                last = n

        if not out:
            if start_line > 1:
                log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail=f"past_end:{start_line}")
                return {"error": f"start_line {start_line} is past the end of the file"}
            log_event("read_file", args, "ok", ctx=ctx, resolved_path=target, detail="empty_file")
            return {"content": "", "start_line": 1, "end_line": 0}
        result = {"content": "\n".join(out), "start_line": first, "end_line": last}
        if next_line is not None:
            result["next_start_line"] = next_line
        log_event("read_file", args, "ok", ctx=ctx, resolved_path=target)
        return result
    except Exception as e:
        log_event("read_file", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}


def _search_files(target):
    """Yield (relative_path, real_path) for each searchable file under `target`.

    `target` is a file or a directory already confined to the sandbox. Skips
    SKIP_DIRS and does not follow symlinked directories. A symlinked file is
    only used if it still resolves inside the sandbox. Only regular files are
    yielded, so a FIFO or device file can never block a search.
    """
    if os.path.isfile(target):
        yield os.path.relpath(target, ALLOWED_ROOT), target
        return
    for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in sorted(filenames):
            rel = os.path.relpath(os.path.join(dirpath, name), ALLOWED_ROOT)
            real = _resolve(rel)
            if real is not None and os.path.isfile(real):
                yield rel, real


def grep(pattern: str, path: str = ".", include: str = "", case_insensitive: bool = False, regex: bool = False, ctx: Context = None) -> dict:
    """Search file contents for text. Returns matching lines as "path:line: text".

    pattern is plain text by default; set regex=true for a regular expression.
    path is a file or directory (default: everything). include is an optional
    filename filter such as "*.py". Skips binary files, files over 1MB, and
    folders like .git and node_modules. At most 200 matches are returned; if
    "truncated" is true, narrow the search with path or include.
    """
    # No audit record, no action. Same refusal as read_file.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    args = {"pattern": pattern, "path": path, "include": include,
            "case_insensitive": case_insensitive, "regex": regex}
    #The pattern checks run before _resolve, so there is no target to record yet.
    if not pattern:
        log_event("grep", args, "error", ctx=ctx, detail="empty_pattern")
        return {"error": "pattern must not be empty"}
    if len(pattern) > MAX_PATTERN_LEN:
        log_event("grep", args, "error", ctx=ctx, detail=f"pattern_too_long:{len(pattern)}")
        return {"error": f"pattern too long (limit is {MAX_PATTERN_LEN} characters)"}
    target = _resolve(path)
    if target is None:
        log_event("grep", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}
    if not os.path.exists(target):
        log_event("grep", args, "error", ctx=ctx, resolved_path=target, detail="doesnt_exist")
        return {"error": "Path does not exist"}
    flags = re.IGNORECASE if case_insensitive else 0
    try:
        matcher = re.compile(pattern if regex else re.escape(pattern), flags)
        name_filter = _glob_to_regex(include) if include else None
    except re.error as e:
        log_event("grep", args, "error", ctx=ctx, resolved_path=target, detail=f"invalid_pattern:{e}")
        return {"error": f"Invalid pattern: {e}"}

    matches, used, truncated, scanned = [], 0, False, 0
    deadline = time.monotonic() + SEARCH_TIME_BUDGET
    try:
        for rel, real in _search_files(target):
            if name_filter and not name_filter.match(os.path.basename(rel)):
                continue
            scanned += 1
            if scanned > MAX_FILES_SCANNED or time.monotonic() > deadline:
                truncated = True
                break
            try:
                if os.path.getsize(real) > MAX_FILE_BYTES or _looks_binary(real):
                    continue
                with open(real, "r", encoding="utf-8", errors="replace") as f:
                    for n, line in enumerate(f, start=1):
                        if matcher.search(line):
                            text = line.rstrip("\r\n")
                            if len(text) > 200:
                                text = text[:200] + "..."
                            entry = f"{rel}:{n}: {text}"
                            used += len(entry.encode("utf-8")) + 1
                            if len(matches) >= MAX_GREP_RESULTS or used > MAX_READ_BYTES:
                                truncated = True
                                break
                            matches.append(entry)
            except OSError:
                continue  # unreadable file: skip it
            if truncated:
                break
    except Exception as e:
        log_event("grep", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}
    log_event("grep", args, "ok", ctx=ctx, resolved_path=target)
    return {"matches": matches, "truncated": truncated, "files_searched": min(scanned, MAX_FILES_SCANNED)}


def _glob_to_regex(pattern):
    """Turn a simple glob into a compiled regex.

    Supports * (anything except /), ? (one character except /) and ** (any
    number of folders). Everything else is matched literally.
    """
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile("^" + out + "$")


def find_files(pattern: str, path: str = ".", ctx: Context = None) -> dict:
    """Find files by name. Returns {"files": [...]} as paths relative to the root.

    Patterns: * matches within one folder, ** matches across folders, ? matches
    one character. A pattern with no "/" (like "*.py") matches file names at any
    depth; a pattern with "/" (like "src/**/*.py") matches the path from the
    search folder. Skips .git, node_modules and similar. At most 200 results;
    if "truncated" is true, narrow the search.
    """
    # No audit record, no action. Same refusal as read_file.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    args = {"pattern": pattern, "path": path}
    #The pattern checks run before _resolve, so there is no target to record yet.
    if not pattern:
        log_event("find_files", args, "error", ctx=ctx, detail="empty_pattern")
        return {"error": "pattern must not be empty"}
    if len(pattern) > MAX_PATTERN_LEN:
        log_event("find_files", args, "error", ctx=ctx, detail=f"pattern_too_long:{len(pattern)}")
        return {"error": f"pattern too long (limit is {MAX_PATTERN_LEN} characters)"}
    target = _resolve(path)
    if target is None:
        log_event("find_files", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}
    if not os.path.isdir(target):
        log_event("find_files", args, "error", ctx=ctx, resolved_path=target, detail="not_a_directory")
        return {"error": "Path is not a directory"}
    matcher = _glob_to_regex(pattern)
    by_name = "/" not in pattern

    files, truncated, scanned = [], False, 0
    deadline = time.monotonic() + SEARCH_TIME_BUDGET
    try:
        for rel, _real in _search_files(target):
            scanned += 1
            if scanned > MAX_FILES_SCANNED or time.monotonic() > deadline:
                truncated = True
                break
            sub_path = os.path.relpath(os.path.join(ALLOWED_ROOT, rel), target)
            if matcher.match(os.path.basename(rel) if by_name else sub_path):
                if len(files) >= MAX_FIND_RESULTS:
                    truncated = True
                    break
                files.append(rel)
    except Exception as e:
        log_event("find_files", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}
    log_event("find_files", args, "ok", ctx=ctx, resolved_path=target)
    return {"files": files, "truncated": truncated}


def _atomic_write(target, text):
    """Write `text` to `target` so a crash never leaves a half-written file.

    Writes to a temp file in the same directory, then swaps it into place with
    os.replace (atomic on the same filesystem). Keeps the original file's
    permission bits when overwriting. newline="" writes line endings exactly
    as given instead of translating them.
    """
    directory = os.path.dirname(target)
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".tmp-write-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        if os.path.exists(target):
            os.chmod(tmp_path, os.stat(target).st_mode & 0o7777)
        os.replace(tmp_path, target)
    except BaseException:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def write_file(path: str, content: str, overwrite: bool = False, ctx: Context = None) -> dict:
    """Create a text file with the given content (up to 16KB).

    Refuses to replace an existing file unless overwrite is true. To change
    part of an existing file, use edit_file instead; to add to the end of an
    existing file, use append_file. The parent directory must
    already exist. Returns {"written": path, "bytes": n} or {"error": "..."}.
    """
    # No audit record, no action. Same refusal as read_file.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    #content goes in as length + hash, never the text itself (see _fingerprint).
    args = {"path": path, **_fingerprint("content", content), "overwrite": overwrite}
    target = _resolve(path)
    if target is None:
        log_event("write_file", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}
    if target == ALLOWED_ROOT or os.path.isdir(target):
        log_event("write_file", args, "error", ctx=ctx, resolved_path=target, detail="is_directory")
        return {"error": "Path is a directory, not a file"}
    size = len(content.encode("utf-8"))
    if size > MAX_WRITE_BYTES:
        log_event("write_file", args, "error", ctx=ctx, resolved_path=target, detail=f"content_too_large:{size}")
        return {"error": f"Content too large: {size} bytes (limit is {MAX_WRITE_BYTES} bytes)"}
    if os.path.exists(target) and not overwrite:
        log_event("write_file", args, "error", ctx=ctx, resolved_path=target, detail="already_exists")
        return {"error": "File already exists. Use edit_file to change it, append_file to add to the end, or set overwrite=true."}
    if not os.path.isdir(os.path.dirname(target)):
        log_event("write_file", args, "error", ctx=ctx, resolved_path=target, detail="no_parent_dir")
        return {"error": "Parent directory does not exist"}
    try:
        _atomic_write(target, content)
        #The write has already happened by this point, so this record says what was done, not what is about to be.
        log_event("write_file", args, "ok", ctx=ctx, resolved_path=target, detail=f"bytes_written:{size}")
        return {"written": os.path.relpath(target, ALLOWED_ROOT), "bytes": size}
    except Exception as e:
        log_event("write_file", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}


def edit_file(path: str, old_text: str, new_text: str, ctx: Context = None) -> dict:
    """Replace one exact piece of text in an existing file.

    old_text must appear in the file exactly once; include enough surrounding
    lines to make it unique. The file must be UTF-8 text up to 1MB.
    Returns {"edited": path, "bytes": n} or {"error": "..."}.
    """
    # No audit record, no action. Same refusal as read_file.
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    #old_text and new_text go in as length + hash, never the text itself (see _fingerprint).
    args = {"path": path, **_fingerprint("old_text", old_text), **_fingerprint("new_text", new_text)}
    target = _resolve(path)
    if target is None:
        log_event("edit_file", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}
    if old_text == "":
        log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail="empty_old_text")
        return {"error": "old_text must not be empty"}
    try:
        if not os.path.isfile(target):
            log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail="doesnt_exist")
            return {"error": "File does not exist"}
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail=f"too_large:{size}")
            return {"error": f"File too large to edit: {size} bytes (limit is {MAX_FILE_BYTES} bytes)"}
        # Strict decoding on purpose: unlike read_file, never "replace" bad
        # bytes here, or saving the edit would corrupt the file.
        with open(target, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        count = text.count(old_text)
        if count == 0:
            log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail="old_text_not_found")
            return {"error": "old_text not found in file"}
        if count > 1:
            log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail=f"old_text_not_unique:{count}")
            return {"error": f"old_text appears {count} times; add more context so it matches once"}
        updated = text.replace(old_text, new_text, 1)
        new_size = len(updated.encode("utf-8"))
        if new_size > MAX_FILE_BYTES:
            log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail=f"result_too_large:{new_size}")
            return {"error": f"Result too large: {new_size} bytes (limit is {MAX_FILE_BYTES} bytes)"}
        _atomic_write(target, updated)
        #The edit has already happened by this point, so this record says what was done, not what is about to be.
        log_event("edit_file", args, "ok", ctx=ctx, resolved_path=target, detail=f"bytes_written:{new_size}")
        return {"edited": os.path.relpath(target, ALLOWED_ROOT), "bytes": new_size}
    except UnicodeDecodeError:
        log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail="not_utf8")
        return {"error": "File is not valid UTF-8 text; refusing to edit"}
    except Exception as e:
        log_event("edit_file", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}


def append_file(path: str, content: str, ctx: Context = None) -> dict:
    """Add text to the end of an existing text file.

    Use this to add lines to a file that already exists. To create a new file
    use write_file; to change text already in a file use edit_file. If the file
    does not end with a line break, one is added first so the new text starts
    on its own line. content is added exactly as given, so end it with a line
    break if you want one. Content up to 16KB; the file must be UTF-8 text and
    stay under 1MB. Returns {"appended": path, "bytes_added": n, "bytes": total}
    or {"error": "..."}.
    """
    # Step 0: no audit record, no action. Same refusal as read_file. The raw
    # arguments are captured here, before any step below looks at them;
    # content goes in as length + hash, never the text itself (see _fingerprint).
    if not LOGGING_OK:
        return {"error": "Tool temporarily unavailable"}
    args = {"path": path, **_fingerprint("content", content)}

    # Step 1: confine the path to the sandbox, exactly like every other tool.
    # _resolve returns None for anything outside ALLOWED_ROOT, including "../"
    # tricks and symlinks that point out of the sandbox.
    target = _resolve(path)
    if target is None:
        log_event("append_file", args, "denied", ctx=ctx, detail="outside_root")
        return {"error": "Access denied: path outside allowed root"}

    # Step 2: refuse empty content. Appending nothing would "succeed" while
    # doing nothing, which could let the model believe it finished a task.
    if content == "":
        log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail="empty_content")
        return {"error": "content must not be empty"}

    # Step 3: cap how much one call can add, using the same 16 KiB limit as
    # write_file. Measured in UTF-8 bytes, which is what ends up on disk.
    added = len(content.encode("utf-8"))
    if added > MAX_WRITE_BYTES:
        log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail=f"content_too_large:{added}")
        return {"error": f"Content too large: {added} bytes (limit is {MAX_WRITE_BYTES} bytes)"}

    try:
        # Step 4: the file must already exist and be a regular file. Creating
        # files is write_file's job, so the three write tools never overlap:
        # write_file creates, edit_file changes, append_file adds to the end.
        if not os.path.exists(target):
            log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail="doesnt_exist")
            return {"error": "File does not exist. Use write_file to create it."}
        if os.path.isdir(target):
            log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail="is_directory")
            return {"error": "Path is a directory, not a file"}
        if not os.path.isfile(target):
            log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail="not_a_file")
            return {"error": "Not a regular file"}   # e.g. a FIFO or device, which could block

        # Step 5: refuse files that are already too big to work with, the same
        # 1 MiB limit read_file and edit_file use.
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail=f"too_large:{size}")
            return {"error": f"File too large to append to: {size} bytes (limit is {MAX_FILE_BYTES} bytes)"}

        # Step 6: read the current contents. Strict UTF-8 on purpose (no
        # errors="replace"): we write the whole file back below, so replacing
        # bad bytes would silently corrupt the file. newline="" keeps the line
        # endings exactly as they are on disk instead of translating them.
        with open(target, "r", encoding="utf-8", newline="") as f:
            text = f.read()

        # Step 7: decide whether a line break is needed between the old text and
        # the new. Without this, appending "goodbye" to a file that ends in
        # "hello" (no newline) produces "hellogoodbye" on one line.
        #   - Empty file: nothing to separate, so no line break.
        #   - File already ends with a line break: none needed.
        #   - Otherwise add one, matching the file's own style: "\r\n" if the
        #     file uses Windows line endings, "\n" otherwise, so endings stay
        #     consistent within the file.
        if text == "" or text.endswith(("\n", "\r")):
            separator = ""
        elif "\r\n" in text:
            separator = "\r\n"
        else:
            separator = "\n"

        # Step 8: build the new contents and check the result still fits under
        # the 1 MiB file limit, so read_file and edit_file can still open it.
        updated = text + separator + content
        new_size = len(updated.encode("utf-8"))
        if new_size > MAX_FILE_BYTES:
            log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail=f"result_too_large:{new_size}")
            return {"error": f"Result too large: {new_size} bytes (limit is {MAX_FILE_BYTES} bytes)"}

        # Step 9: write it back atomically (temp file, then swap into place), so
        # a crash mid-write can never leave a half-written file. _atomic_write
        # also keeps the file's permission bits.
        _atomic_write(target, updated)

        # Step 10: report what happened. "bytes_added" includes any separator
        # line break we inserted; "bytes" is the new total size of the file.
        # The audit record goes in first, with the same bytes_added figure the
        # model sees. The append has already happened at this point.
        bytes_added = len((separator + content).encode("utf-8"))
        log_event("append_file", args, "ok", ctx=ctx, resolved_path=target, detail=f"bytes_appended:{bytes_added}")
        return {
            "appended": os.path.relpath(target, ALLOWED_ROOT),
            "bytes_added": bytes_added,
            "bytes": new_size,
        }
    except UnicodeDecodeError:
        log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail="not_utf8")
        return {"error": "File is not valid UTF-8 text; refusing to append"}
    except Exception as e:
        log_event("append_file", args, "error", ctx=ctx, resolved_path=target, detail=f"exception:{e}")
        return {"error": str(e)}


# Register only the enabled tools. A tool that is not registered does not
# appear in tools/list, so the model never learns it exists.
ALL_TOOLS = {f.__name__: f for f in (list_directory, read_file, grep, find_files, write_file, edit_file, append_file)}
for _name in sorted(ENABLED_TOOLS):
    if _name not in ALL_TOOLS:
        print(f"WARNING: ENABLED_TOOLS names unknown tool {_name!r}; ignoring")
        continue
    mcp.tool()(ALL_TOOLS[_name])
print(f"Enabled tools: {', '.join(sorted(n for n in ENABLED_TOOLS if n in ALL_TOOLS))}", flush=True)

# Start the server and block, serving tools over HTTP to any MCP client.
# host="0.0.0.0" listens on all interfaces (e.g. reachable from other containers).
mcp.run(transport="streamable-http", host="0.0.0.0", port=8000)
