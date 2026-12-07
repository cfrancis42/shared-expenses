"""Exercise the real browser UI with an in-memory Supabase-shaped fixture."""
import os
from pathlib import Path
import re

from playwright.sync_api import sync_playwright

root = Path(__file__).resolve().parents[1]
html = (root / "index.html").read_text()
html = re.sub(r'<script src="[^"]+"></script>', '', html)
html = re.sub(r'<link\b[^>]*>', '', html)
fixture = (root / "tests/payment-ui.js").read_text()
app = (root / "app.js").read_text()
html = html.replace('</body>', f'<script>{fixture}\n{app}</script></body>')
origin = "http://localhost:43107/"

with sync_playwright() as playwright:
    browser = playwright.chromium.launch(
        executable_path=os.environ.get("CHROMIUM", "/usr/bin/chromium"),
        args=["--disable-background-networking", "--no-proxy-server",
              "--host-resolver-rules=MAP * ~NOTFOUND"],
        timeout=15000,
    )
    context = browser.new_context(service_workers="block")
    context.route("**/*", lambda route: route.fulfill(
        body=html, content_type="text/html"
    ) if route.request.url == origin else route.abort())
    page = context.new_page()
    page.goto(origin, wait_until="domcontentloaded", timeout=15000)
    marker = page.locator("body[data-tests]")
    result = marker.get_attribute("data-tests", timeout=10000)
    if not result or not result.startswith("passed-"):
        raise SystemExit(result or "Browser fixture did not finish.")
    print(result.split("-")[1] + " Chromium UI assertions passed")
    browser.close()
