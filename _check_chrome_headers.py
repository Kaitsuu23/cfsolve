import asyncio, threading, http.server, socketserver, json
from patchright.async_api import async_playwright
captured = {}
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        captured.update({k.lower(): v for k, v in self.headers.items()})
        b=b"<html><body>ok</body></html>"
        self.send_response(200); self.send_header("Content-Type","text/html"); self.send_header("Content-Length",str(len(b))); self.end_headers(); self.wfile.write(b)
    def log_message(self,*a): pass
srv = socketserver.TCPServer(("127.0.0.1",0),H); port=srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
async def main():
    async with async_playwright() as pw:
        b = await pw.chromium.launch(channel="chrome", headless=True)
        p = await b.new_page()
        await p.goto(f"http://127.0.0.1:{port}/test")
        await b.close()
asyncio.run(main())
keys = ["user-agent","sec-ch-ua","sec-ch-ua-mobile","sec-ch-ua-platform","accept","accept-language","accept-encoding","sec-fetch-site","sec-fetch-mode","sec-fetch-dest","sec-fetch-user","upgrade-insecure-requests","priority","connection"]
print(json.dumps({k: captured.get(k) for k in keys}, indent=2))
srv.shutdown()
