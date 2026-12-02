import subprocess, sys
import gradio as gr
import spaces

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)

from mcp_slim.builtin_tools import (
    slim_fetch as _fetch,
    slim_extract as _extract,
    slim_more as _more,
    slim_stats as _stats,
    PageStore,
)
from mcp_slim.compressor import DEFAULT_CONFIG

_STORE = PageStore()
_STATS = {"calls": 0, "tokens_saved": 0, "pages_spilled": 0}

@spaces.GPU
def slim_fetch(url: str) -> str:
    """Fetch any HTTP/HTTPS URL and return a token-compressed, secret-redacted version."""
    _STATS["calls"] += 1
    return _fetch(url, DEFAULT_CONFIG, _STORE)

def slim_extract(url: str, query: str) -> str:
    """Fetch a URL and return only the compressed sections matching your query keywords."""
    _STATS["calls"] += 1
    return _extract(url, query, DEFAULT_CONFIG, _STORE)

def slim_more(page_id: str, page: int = 2) -> str:
    """Retrieve the next page of a large spilled mcp-slim response."""
    return _more(page_id, page, _STORE)

def slim_stats() -> str:
    """Show current mcp-slim session compression statistics."""
    return _stats(_STATS)

with gr.Blocks(title="mcp-slim") as demo:
    gr.Markdown("# mcp-slim Remote MCP Server")
    gr.Interface(fn=slim_fetch, inputs="text", outputs="text")
    gr.Interface(fn=slim_extract, inputs=["text", "text"], outputs="text")
    gr.Interface(fn=slim_more, inputs=["text", "number"], outputs="text")

demo.launch(mcp_server=True)
