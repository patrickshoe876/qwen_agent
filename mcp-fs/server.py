from mcp.server.mcpserver import MCPServer
import os

mcp = MCPServer("filesystem")

ALLOWED_ROOT = os.path.realpath(os.environ.get("AGENT_ROOT", os.getcwd()))

def _resolve(path):
    """Resolve a path and verify it stays inside ALLOWED_ROOT."""
    target = os.path.realpath(os.path.join(ALLOWED_ROOT, path))
    if target != ALLOWED_ROOT and not target.startswith(ALLOWED_ROOT + os.sep):
        return None
    return target

@mcp.tool()
def list_directory(path: str = ".") -> dict:
    """List the files and folders in a given directory path."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: path outside allowed root"}
    try:
        return {"files": os.listdir(target)}
    except Exception as e:
        return {"error": str(e)}


@mcp.tool()
def read_file(path: str = ".") -> dict:
    """Read a text file under 100KB."""
    target = _resolve(path)
    if target is None:
        return {"error": "Access denied: file outside allowed path"}
    THRESHOLD_BINARY = 100 * 1024
    try:
        if os.path.getsize(target) > THRESHOLD_BINARY:
            return {"error": "File too large to read"}
        with open(target, "r", errors="replace") as f:
            return {"content": f.read()}
    except Exception as e:
        return {"error": str(e)}


mcp.run(transport="streamable-http", host="0.0.0.0", port=8000)
