"""Minimal MCP filesystem server.

Exposes a small set of filesystem tools to an MCP client over streamable HTTP:
read-only ones (list_directory, read_file, grep, find_files) and optional write
ones (write_file, edit_file). Every path is confined to a single allowed root
so the agent can never reach outside its sandbox.
"""
from mcp.server.mcpserver import MCPServer
import os
import re
import tempfile
import time

# The MCP server instance. Tools are registered at the bottom of this file,
# and only the ones named in ENABLED_TOOLS are advertised to clients.
mcp = MCPServer("filesystem")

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
#   ENABLED_TOOLS=list_directory,read_file,grep,find_files,write_file,edit_file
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

def list_directory(path: str = ".") -> dict:
    """List the files and folders in a directory (defaults to the sandbox root).

    Returns {"files": [...]} on success, or {"error": "..."} if the path is
    outside the sandbox or cannot be listed. Errors are returned as data rather
    than raised so the client always gets a well-formed tool result.
    """
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    try:
        return {"files": os.listdir(target)}
    except Exception as e:
        return {"error": str(e)}


def _looks_binary(target):
    """True if the file's first 8 KiB contains a NUL byte (a reliable binary sign)."""
    with open(target, "rb") as f:
        return b"\0" in f.read(8192)


def read_file(path: str, start_line: int = 1, max_lines: int = 200) -> dict:
    """Read part of a text file, with line numbers.

    Returns up to max_lines lines (default 200) starting at start_line
    (1-based), and at most about 16KB of text per call. If there is more, the
    result includes "next_start_line"; call again with that value to continue.
    Each line is shown as "<number><TAB><text>". The numbers are for reference
    only: never include them in edit_file's old_text.
    Returns {"content", "start_line", "end_line", optionally "next_start_line"}
    or {"error": "..."}.
    """
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    try:
        if os.path.isdir(target):
            return {"error": "Path is a directory; use list_directory"}
        if not os.path.exists(target):
            return {"error": "File does not exist"}
        if not os.path.isfile(target):
            return {"error": "Not a regular file"}
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            return {"error": f"File too large: {size} bytes (limit is {MAX_FILE_BYTES} bytes). Use grep to find the part you need."}
        if _looks_binary(target):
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
                return {"error": f"start_line {start_line} is past the end of the file"}
            return {"content": "", "start_line": 1, "end_line": 0}
        result = {"content": "\n".join(out), "start_line": first, "end_line": last}
        if next_line is not None:
            result["next_start_line"] = next_line
        return result
    except Exception as e:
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


def grep(pattern: str, path: str = ".", include: str = "", case_insensitive: bool = False, regex: bool = False) -> dict:
    """Search file contents for text. Returns matching lines as "path:line: text".

    pattern is plain text by default; set regex=true for a regular expression.
    path is a file or directory (default: everything). include is an optional
    filename filter such as "*.py". Skips binary files, files over 1MB, and
    folders like .git and node_modules. At most 200 matches are returned; if
    "truncated" is true, narrow the search with path or include.
    """
    if not pattern:
        return {"error": "pattern must not be empty"}
    if len(pattern) > MAX_PATTERN_LEN:
        return {"error": f"pattern too long (limit is {MAX_PATTERN_LEN} characters)"}
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    if not os.path.exists(target):
        return {"error": "Path does not exist"}
    flags = re.IGNORECASE if case_insensitive else 0
    try:
        matcher = re.compile(pattern if regex else re.escape(pattern), flags)
        name_filter = _glob_to_regex(include) if include else None
    except re.error as e:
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
        return {"error": str(e)}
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


def find_files(pattern: str, path: str = ".") -> dict:
    """Find files by name. Returns {"files": [...]} as paths relative to the root.

    Patterns: * matches within one folder, ** matches across folders, ? matches
    one character. A pattern with no "/" (like "*.py") matches file names at any
    depth; a pattern with "/" (like "src/**/*.py") matches the path from the
    search folder. Skips .git, node_modules and similar. At most 200 results;
    if "truncated" is true, narrow the search.
    """
    if not pattern:
        return {"error": "pattern must not be empty"}
    if len(pattern) > MAX_PATTERN_LEN:
        return {"error": f"pattern too long (limit is {MAX_PATTERN_LEN} characters)"}
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    if not os.path.isdir(target):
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
        return {"error": str(e)}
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


def write_file(path: str, content: str, overwrite: bool = False) -> dict:
    """Create a text file with the given content (up to 16KB).

    Refuses to replace an existing file unless overwrite is true. To change
    part of an existing file, use edit_file instead. The parent directory must
    already exist. Returns {"written": path, "bytes": n} or {"error": "..."}.
    """
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    if target == ALLOWED_ROOT or os.path.isdir(target):
        return {"error": "Path is a directory, not a file"}
    size = len(content.encode("utf-8"))
    if size > MAX_WRITE_BYTES:
        return {"error": f"Content too large: {size} bytes (limit is {MAX_WRITE_BYTES} bytes)"}
    if os.path.exists(target) and not overwrite:
        return {"error": "File already exists. Use edit_file to change it, or set overwrite=true."}
    if not os.path.isdir(os.path.dirname(target)):
        return {"error": "Parent directory does not exist"}
    try:
        _atomic_write(target, content)
        return {"written": os.path.relpath(target, ALLOWED_ROOT), "bytes": size}
    except Exception as e:
        return {"error": str(e)}


def edit_file(path: str, old_text: str, new_text: str) -> dict:
    """Replace one exact piece of text in an existing file.

    old_text must appear in the file exactly once; include enough surrounding
    lines to make it unique. The file must be UTF-8 text up to 1MB.
    Returns {"edited": path, "bytes": n} or {"error": "..."}.
    """
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    if old_text == "":
        return {"error": "old_text must not be empty"}
    try:
        if not os.path.isfile(target):
            return {"error": "File does not exist"}
        size = os.path.getsize(target)
        if size > MAX_FILE_BYTES:
            return {"error": f"File too large to edit: {size} bytes (limit is {MAX_FILE_BYTES} bytes)"}
        # Strict decoding on purpose: unlike read_file, never "replace" bad
        # bytes here, or saving the edit would corrupt the file.
        with open(target, "r", encoding="utf-8", newline="") as f:
            text = f.read()
        count = text.count(old_text)
        if count == 0:
            return {"error": "old_text not found in file"}
        if count > 1:
            return {"error": f"old_text appears {count} times; add more context so it matches once"}
        updated = text.replace(old_text, new_text, 1)
        new_size = len(updated.encode("utf-8"))
        if new_size > MAX_FILE_BYTES:
            return {"error": f"Result too large: {new_size} bytes (limit is {MAX_FILE_BYTES} bytes)"}
        _atomic_write(target, updated)
        return {"edited": os.path.relpath(target, ALLOWED_ROOT), "bytes": new_size}
    except UnicodeDecodeError:
        return {"error": "File is not valid UTF-8 text; refusing to edit"}
    except Exception as e:
        return {"error": str(e)}


# Register only the enabled tools. A tool that is not registered does not
# appear in tools/list, so the model never learns it exists.
ALL_TOOLS = {f.__name__: f for f in (list_directory, read_file, grep, find_files, write_file, edit_file)}
for _name in sorted(ENABLED_TOOLS):
    if _name not in ALL_TOOLS:
        print(f"WARNING: ENABLED_TOOLS names unknown tool {_name!r}; ignoring")
        continue
    mcp.tool()(ALL_TOOLS[_name])
print(f"Enabled tools: {', '.join(sorted(n for n in ENABLED_TOOLS if n in ALL_TOOLS))}", flush=True)

# Start the server and block, serving tools over HTTP to any MCP client.
# host="0.0.0.0" listens on all interfaces (e.g. reachable from other containers).
mcp.run(transport="streamable-http", host="0.0.0.0", port=8000)
