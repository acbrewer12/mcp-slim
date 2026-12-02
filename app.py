import subprocess, sys, time, urllib.request
import gradio as gr
import spaces
from fastapi import Request
from fastapi.responses import StreamingResponse, Response

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)
subprocess.Popen([
    "npx", "-y", "supergateway",
    "--stdio", "mcp-slim",
    "--outputTransport", "streamableHttp",
    "--port", "8000",
    "--streamableHttpPath", "/mcp",
])
time.sleep(2)

@spaces.GPU
def status(text: str = "ping"):
    return f"mcp-slim active: {text}"

demo = gr.Interface(fn=status, inputs="text", outputs="text", title="mcp-slim")

@demo.app.api_route("/mcp", methods=["GET", "POST", "DELETE", "OPTIONS"])
async def mcp_proxy(request: Request):
    body = await request.body()
    headers = {k: v for k, v in request.headers.items() if k.lower() in {"content-type", "accept", "mcp-session-id"}}
    url = f"http://127.0.0" + (f"?{request.url.query}" if request.url.query else "")
    req = urllib.request.Request(url, data=body or None, headers=headers, method=request.method)
    try:
        resp = urllib.request.urlopen(req, timeout=60)
        resp_headers = {k: v for k, v in resp.headers.items() if k.lower() in {"content-type", "mcp-session-id"}}
        if "text/event-stream" in resp.headers.get("Content-Type", ""):
            def stream():
                while chunk := resp.read(1024):
                    yield chunk
            return StreamingResponse(stream(), headers=resp_headers, media_type="text/event-stream")
        return Response(content=resp.read(), status_code=resp.status, headers=resp_headers)
    except urllib.error.HTTPError as e:
        return Response(content=e.read(), status_code=e.code)

if __name__ == "__main__":
    demo.launch()
