import subprocess, sys, time, urllib.request
import gradio as gr
import spaces
from fastapi import Request
from fastapi.responses import StreamingResponse, Response

subprocess.run([sys.executable, "-m", "pip", "install", "--no-deps", "."], check=True)
subprocess.Popen([
    "npx", "-y", "supergateway",
    "--stdio", "mcp-slim",
    "--port", "8000",
    "--ssePath", "/sse",
    "--messagePath", "/message",
])
time.sleep(2)

@spaces.GPU
def status(text: str = "ping"):
    return f"mcp-slim active: {text}"

demo = gr.Interface(fn=status, inputs="text", outputs="text", title="mcp-slim")

@demo.app.get("/sse")
async def sse_proxy():
    def stream():
        with urllib.request.urlopen("http://127.0.0") as resp:
            while chunk := resp.read(1024):
                yield chunk
    return StreamingResponse(stream(), media_type="text/event-stream")

@demo.app.post("/message")
async def msg_proxy(request: Request):
    body = await request.body()
    url = f"http://127.0.0?{request.url.query}"
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req) as resp:
        return Response(content=resp.read(), status_code=resp.status)

if __name__ == "__main__":
    demo.launch()
