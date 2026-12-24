import asyncio, rnet, json
from datetime import timedelta
async def main():
    c = rnet.Client(emulation=rnet.Emulation.Chrome145, cookie_store=True, timeout=timedelta(seconds=20), user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
    hdr = {
      "sec-ch-ua": '"Chromium";v="159", "Not;A=Brand";v="24", "Google Chrome";v="159"',
      "sec-ch-ua-mobile": "?0",
      "sec-ch-ua-platform": '"Linux"',
      "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
      "accept-language": "en-US,en;q=0.9",
      "sec-fetch-site": "none",
      "sec-fetch-mode": "navigate",
      "sec-fetch-dest": "document",
      "sec-fetch-user": "?1",
      "upgrade-insecure-requests": "1",
    }
    # cookie jar test
    cookie = rnet.Cookie(name="cf_clearance", value="abc123", domain="httpbin.org")
    c.cookie_jar.add(cookie, "https://httpbin.org")
    r = await c.get("https://httpbin.org/headers", headers=hdr)
    d = await r.json()
    h = d.get("headers", {})
    print(json.dumps({k:v for k,v in h.items() if k.lower() in ("user-agent","sec-ch-ua","sec-ch-ua-mobile","sec-ch-ua-platform","accept","accept-language","accept-encoding","sec-fetch-site","sec-fetch-mode","sec-fetch-dest","sec-fetch-user","upgrade-insecure-requests","priority","cookie")}, indent=2))
asyncio.run(main())
