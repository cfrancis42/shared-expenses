"""Exercise the real browser UI with an in-memory Supabase-shaped fixture."""
import os
from pathlib import Path
import re

from playwright.sync_api import expect, sync_playwright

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
    ) if route.request.url in (origin, origin + "?manual") else route.abort())
    page = context.new_page()
    page.goto(origin, wait_until="domcontentloaded", timeout=15000)
    marker = page.locator("body[data-tests]")
    result = marker.get_attribute("data-tests", timeout=10000)
    if not result or not result.startswith("passed-"):
        raise SystemExit(result or "Browser fixture did not finish.")
    print(result.split("-")[1] + " Chromium UI assertions passed")
    page.close()

    def sign_in(tab):
        tab.goto(origin + "?manual", wait_until="domcontentloaded")
        tab.evaluate("document.querySelector('#login-form').dispatchEvent(new Event('submit', {cancelable: true}))")
        expect(tab.locator("#app-screen")).to_be_visible()
        tab.locator('[data-page="summary-page"]').click()
        expect(tab.locator("#record-payment")).to_be_enabled()

    sender = context.new_page()
    peer = context.new_page()
    for tab in (sender, peer):
        sign_in(tab)
        # Open both copies of the form before either creates a pending marker.
        tab.locator("#record-payment").click()
        expect(tab.locator("#payment-dialog")).to_be_visible()
    sender.evaluate("""() => {
        const original = db.rpc.bind(db);
        db.rpc = (name, args) => name === 'v11_write_payment'
            ? (requests.push(args), new Promise(() => {}))
            : original(name, args);
    }""")
    sender.locator("#payment-amount").fill("3.00")
    sender.locator("#save-payment").click()
    expect(sender.locator("#save-payment")).to_be_disabled()
    request_id = sender.evaluate("requests[0].request_id")
    peer.locator("#payment-amount").fill("3.00")
    peer.locator("#save-payment").click()
    expect(peer.locator("#payment-message")).to_contain_text("previous payment request")
    assert peer.evaluate("requests.length") == 0, "A second live tab submitted despite the marker"
    sender.close()

    recovered = context.new_page()
    sign_in(recovered)
    expect(recovered.locator("#record-payment")).to_have_text("Check Payment History")
    recovered.evaluate("window.laterPayment = syntheticPayments.pop()")
    recovered.locator("#record-payment").click()
    expect(recovered.locator("#history-message")).to_contain_text("purchases")
    expect(recovered.locator("#payment-recovery")).to_contain_text("still be processing")
    expect(recovered.locator("#confirm-payment-review")).to_be_disabled()
    assert recovered.evaluate("localStorage.getItem(paymentStorageKey())") == request_id
    recovered.evaluate("""syntheticPayments.push({
        ...window.laterPayment, payment_id: 'unrelated', cents: '900'
    })""")
    recovered.locator("#clear-history").click()
    expect(recovered.locator("#confirm-payment-review")).to_be_enabled()
    expect(recovered.locator("#payment-recovery")).to_contain_text("matching payment or correction")
    # An unrelated row is not proof of the lost request's outcome. Leave the
    # reminder in place until the matching entry becomes visible.
    assert recovered.evaluate("localStorage.getItem(paymentStorageKey())") == request_id
    recovered.evaluate("syntheticPayments.push(window.laterPayment)")
    recovered.locator("#clear-history").click()
    expect(recovered.locator("#confirm-payment-review")).to_be_enabled()
    expect(recovered.locator("#confirm-payment-review")).to_have_text("I found the matching entry")
    recovered.locator("#confirm-payment-review").click()
    assert recovered.evaluate("requests.length === 0 && !localStorage.getItem(paymentStorageKey())")
    print("PASS cross-tab guard and delayed-commit History recovery after closing the sender tab")
    context.close()

    unavailable = browser.new_context(service_workers="block")
    unavailable.route("**/*", lambda route: route.fulfill(
        body=html, content_type="text/html"
    ) if route.request.url == origin + "?manual" else route.abort())
    unavailable.add_init_script("""for (const method of ['getItem', 'setItem', 'removeItem']) {
        Storage.prototype[method] = () => { throw new DOMException('Blocked', 'SecurityError'); };
    }""")
    tab = unavailable.new_page()
    sign_in(tab)
    tab.locator("#record-payment").click()
    expect(tab.locator("#payment-retry-help")).to_contain_text("check History")
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-message")).to_contain_text("Retry this same request")
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-dialog")).to_be_hidden()
    assert tab.evaluate("requests.length === 2 && requests[0].request_id === requests[1].request_id")
    print("PASS blocked storage preserves same-tab in-memory retry and displays manual recovery guidance")
    unavailable.close()
    browser.close()
