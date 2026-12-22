"""官方 mcp 库（FastMCP）的本地替身，只用于本机测试。

真库装不上（沙盒连不上 PyPI，pydantic-core 等要编译 Rust）。这里只模仿 main.py 用到的部分，
并照 mcp v1.28.0 源码的走法处理报错：
  * tools/base.py Tool.run：任何异常 -> ToolError(f"Error executing tool {name}: {e}")
  * lowlevel/server.py call_tool：异常 -> CallToolResult(isError=True, content=[TextContent(str(e))])
Context 只提供 main.py 读的两样：request_context.request.headers、session.client_params.clientInfo.name。

传输层不是 MCP 的 streamable-http，而是一个最小的 JSON-RPC over HTTP：
POST /mcp  {"jsonrpc":"2.0","id":1,"method":"tools/list"|"tools/call","params":{...}}
请求头 X-Client-Name 模拟 MCP 初始化时的 clientInfo.name。
"""

import asyncio
import base64
import inspect
import json
import typing
from types import SimpleNamespace


class Image:
    def __init__(self, data=None, format=None, path=None):
        self.data = data
        self._format = format or "png"

    def to_content(self):
        return {"type": "image", "mimeType": f"image/{self._format}", "data": base64.b64encode(self.data).decode()}


class _Headers(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class Context:
    def __init__(self, headers=None, client_name=None):
        self.request_context = SimpleNamespace(request=SimpleNamespace(headers=_Headers(headers or {})))
        info = SimpleNamespace(name=client_name) if client_name else None
        self.session = SimpleNamespace(client_params=SimpleNamespace(clientInfo=info))


def _ctx_param(fn):
    hints = typing.get_type_hints(fn)
    for name, ann in hints.items():
        if inspect.isclass(ann) and issubclass(ann, Context):
            return name
    return None


def _content(result):
    if result is None:
        return []
    if isinstance(result, Image):
        return [result.to_content()]
    if isinstance(result, (list, tuple)):
        out = []
        for item in result:
            out.extend(_content(item))
        return out
    if isinstance(result, str):
        return [{"type": "text", "text": result}]
    return [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]


class FastMCP:
    def __init__(self, name=None, host="127.0.0.1", port=8000, transport_security=None, **_):
        self.name = name
        self.settings = SimpleNamespace(host=host, port=port, transport_security=transport_security)
        self.tools = {}

    def tool(self, name=None, **_):
        def deco(fn):
            self.tools[name or fn.__name__] = fn
            return fn
        return deco

    def list_tools(self):
        out = []
        for name, fn in self.tools.items():
            sig = inspect.signature(fn)
            ctx = _ctx_param(fn)
            params = [p for p in sig.parameters if p != ctx]
            out.append({"name": name, "description": (fn.__doc__ or "").strip(), "params": params})
        return out

    async def call(self, name, arguments, headers=None, client_name=None):
        fn = self.tools.get(name)
        if fn is None:
            return {"isError": True, "content": [{"type": "text", "text": f"Unknown tool: {name}"}]}
        kwargs = dict(arguments or {})
        ctx = _ctx_param(fn)
        if ctx:
            kwargs[ctx] = Context(headers, client_name)
        try:
            result = await fn(**kwargs)
        except Exception as e:  # noqa: BLE001
            return {"isError": True, "content": [{"type": "text", "text": f"Error executing tool {name}: {e}"}]}
        return {"isError": False, "content": _content(result)}

    def run(self, transport="streamable-http"):
        asyncio.run(self._serve())

    async def _serve(self):
        server = await asyncio.start_server(self._handle, self.settings.host, self.settings.port)
        async with server:
            await server.serve_forever()

    async def _handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip()] = v.strip()
            length = int(_Headers(headers).get("content-length", "0") or 0)
            body = await reader.readexactly(length) if length else b""
            if method != "POST" or not path.startswith("/mcp"):
                payload, status = {"error": "not found"}, 404
            else:
                req = json.loads(body or b"{}")
                if req.get("method") == "tools/list":
                    result = {"tools": self.list_tools()}
                else:
                    params = req.get("params") or {}
                    result = await self.call(
                        params.get("name"), params.get("arguments"),
                        headers=headers, client_name=_Headers(headers).get("x-client-name"),
                    )
                payload, status = {"jsonrpc": "2.0", "id": req.get("id"), "result": result}, 200
            data = json.dumps(payload, ensure_ascii=False).encode()
            writer.write(
                f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode()
                + data
            )
            await writer.drain()
        except Exception:  # noqa: BLE001
            pass
        finally:
            writer.close()
