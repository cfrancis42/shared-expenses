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
    expect(peer.locator("#recovery-dialog")).to_be_visible()
    expect(peer.locator("#recovery-message")).to_contain_text("still be processing")
    assert peer.evaluate("requests.length") == 0, "A second live tab submitted despite the marker"
    sender.close()

    recovered = context.new_page()
    sign_in(recovered)
    expect(recovered.locator("#record-payment")).to_have_text("Recover Payment Request")
    recovered.locator("#record-payment").click()
    expect(recovered.locator("#recovery-request-id")).to_have_value(request_id)
    expect(recovered.locator("#recovery-message")).to_contain_text("still be processing")
    assert recovered.evaluate("(id) => localStorage.getItem(paymentStorageKey() + ':' + id)", request_id) == request_id

    # Unrelated History already exists. Only an outcome for the exact ID can clear its marker.
    recovered.evaluate("""(id) => requestOutcomes.set(id, {
        status: 'committed', action: 'record', payment_id: 'delayed'
    })""", request_id)
    recovered.locator("#fence-payment-request").click()
    expect(recovered.locator("#recovery-message")).to_contain_text("payment completed")
    assert recovered.evaluate("(id) => recoveryCalls.at(-1).request_id === id && recoveryCalls.at(-1).fence", request_id)
    assert recovered.evaluate("(id) => !localStorage.getItem(paymentStorageKey() + ':' + id)", request_id)
    assert recovered.evaluate("requests.length") == 0
    recovered.locator("#close-recovery").click()

    # Distinct outstanding IDs remain tracked when two tabs race to submit.
    waiting_id, other_id = recovered.evaluate("""() => {
        const ids = [crypto.randomUUID(), crypto.randomUUID()];
        for (const id of ids) localStorage.setItem(paymentStorageKey() + ':' + id, id);
        return ids;
    }""")
    recovered.locator("#recover-payment").click()
    expect(recovered.locator("#recovery-message")).to_contain_text("still be processing")
    recovered.locator("#recovery-request-id").fill(waiting_id)
    expect(recovered.locator("#fence-payment-request")).to_be_hidden()
    recovered.locator("#check-payment-request").click()
    expect(recovered.locator("#fence-payment-request")).to_be_visible()
    recovered.locator("#fence-payment-request").click()
    expect(recovered.locator("#recovery-message")).to_contain_text("cannot take effect")
    assert recovered.evaluate("(id) => requestOutcomes.get(id).status", waiting_id) == "fenced"
    assert recovered.evaluate("(id) => localStorage.getItem(paymentStorageKey() + ':' + id)", other_id) == other_id
    recovered.locator("#close-recovery").click()
    recovered.locator("#recover-payment").click()
    expect(recovered.locator("#recovery-request-id")).to_have_value(other_id)
    expect(recovered.locator("#recovery-message")).to_contain_text("still be processing")
    recovered.locator("#fence-payment-request").click()
    expect(recovered.locator("#recovery-message")).to_contain_text("cannot take effect")
    recovered.locator("#close-recovery").click()
    expect(recovered.locator("#record-payment")).to_have_text("Record Payment")
    print("PASS cross-tab guard, delayed authenticated outcomes, and fencing without losing another marker")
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
    expect(tab.locator("#payment-retry-help")).to_contain_text("Keep this request ID")
    retained_id = tab.locator("#payment-request-id").input_value()
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-message")).to_contain_text("Retry this same request")
    tab.evaluate("""() => {
        const original = db.rpc.bind(db);
        db.rpc = (name, args) => {
            db.rpc = original;
            requests.push(args);
            return { error: { code: '42501', message: 'Temporary authorization failure' } };
        };
    }""")
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-dialog")).to_be_visible()
    expect(tab.locator("#payment-message")).to_contain_text("Retry this same request")
    assert tab.evaluate("(id) => pendingPayment.request_id === id", retained_id)
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-dialog")).to_be_hidden()
    assert tab.evaluate("requests.length === 3 && requests.every(request => request.request_id === requests[0].request_id)")
    assert tab.evaluate("(id) => requests[0].request_id === id", retained_id)
    tab.close()
    tab = unavailable.new_page()
    sign_in(tab)
    tab.evaluate("""(id) => {
        requestOutcomes.set(id, {status: 'committed', action: 'reverse', payment_id: 'payment'});
        balance = {...balance, enabled: false};
    }""", retained_id)
    tab.locator("#recover-payment").click()
    tab.locator("#recovery-request-id").fill(retained_id)
    tab.locator("#check-payment-request").click()
    expect(tab.locator("#recovery-message")).to_contain_text("reversal completed")
    expect(tab.locator("#fence-payment-request")).to_be_hidden()
    expect(tab.locator("#settlement-result")).to_contain_text("paused")
    assert tab.evaluate("requests.length") == 0
    print("PASS blocked storage preserves exact retry through ambiguous denial and accepts a manual reversal ID while paused")
    unavailable.close()
    late_failure = browser.new_context(service_workers="block")
    late_failure.route("**/*", lambda route: route.fulfill(
        body=html, content_type="text/html"
    ) if route.request.url == origin + "?manual" else route.abort())
    tab = late_failure.new_page()
    sign_in(tab)
    tab.locator("#record-payment").click()
    expect(tab.locator("#payment-request-id")).to_be_hidden()
    tab.evaluate("""() => {
        const original = Storage.prototype.setItem;
        Storage.prototype.setItem = function (key, value) {
            if (this === sessionStorage && key === paymentStorageKey()) {
                throw new DOMException('Quota full', 'QuotaExceededError');
            }
            return original.call(this, key, value);
        };
    }""")
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-request-id")).to_be_visible()
    expect(tab.locator("#payment-message")).to_contain_text("then select Save payment again")
    assert tab.evaluate("requests.length") == 0
    recovery_id = tab.locator("#payment-request-id").input_value()
    tab.locator("#save-payment").click()
    expect(tab.locator("#payment-message")).to_contain_text("Retry this same request")
    assert tab.evaluate("(id) => requests[0].request_id === id", recovery_id)
    print("PASS persistence failure after preflight reveals the exact ID before dispatch")
    late_failure.close()
    # Verify native disclosure keyboard behavior and the compact layout with
    # production CSS at a narrow mobile viewport; never submit a payment.
    edit_context = browser.new_context(service_workers="block", viewport={"width": 320, "height": 760})
    styled_html = html.replace("</head>", f"<style>{(root / 'style.css').read_text()}</style></head>")
    edit_context.route("**/*", lambda route: route.fulfill(
        body=styled_html, content_type="text/html"
    ) if route.request.url == origin + "?manual" else route.abort())
    tab = edit_context.new_page()
    sign_in(tab)
    tab.locator('[data-page="history-page"]').click()
    payment = tab.locator(".payment-card")
    purchase = tab.locator(".purchase-card:not(.payment-card)")
    expect(payment.locator(".purchase-description")).to_have_text("Payment")
    expect(payment.locator(".purchase-amount")).to_have_text("$2.00")
    expect(payment.locator(".purchase-details").first).to_have_text("Jan 2, 2026 (UTC)")
    expect(payment.locator(".purchase-details").last).to_have_text("Synthetic B → Synthetic A")
    for width in (320, 390, 768, 1440):
        tab.set_viewport_size({"width": width, "height": 760})
        assert payment.evaluate("(card) => getComputedStyle(card).backgroundColor") == "rgb(237, 245, 241)"
        assert purchase.evaluate("(card) => getComputedStyle(card).backgroundColor") == "rgba(0, 0, 0, 0)"
        assert payment.evaluate("(card) => getComputedStyle(card).borderInlineStartWidth") == "0px"
        for name in (".purchase-description", ".purchase-amount"):
            for prop in ("fontSize", "fontWeight"):
                read = f"(el) => getComputedStyle(el).{prop}"
                assert payment.locator(name).evaluate(read) == purchase.locator(name).evaluate(read)
        a = payment.locator(".purchase-amount").bounding_box()
        b = purchase.locator(".purchase-amount").bounding_box()
        assert abs((a["x"] + a["width"]) - (b["x"] + b["width"])) < 1
        assert payment.evaluate("(card) => card.scrollWidth <= card.clientWidth + 1")
        assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert payment.locator(".payment-edit-actions summary").evaluate(
            "(el) => getComputedStyle(el).backgroundColor") == "rgb(36, 87, 79)"
    # The original amount and explicit reversal label remain readable in the
    # same layout, and reversed payments still have no Edit action.
    tab.set_viewport_size({"width": 320, "height": 760})
    tab.evaluate("""renderPayment({...syntheticPayments[0],
        action: 'reverse', original_cents: '300'})""")
    reversed_card = tab.locator(".payment-card").last
    expect(reversed_card.locator(".purchase-description")).to_have_text("Payment reversed")
    expect(reversed_card.locator(".purchase-amount")).to_have_text("$3.00")
    expect(reversed_card.locator(".payment-edit-actions")).to_have_count(0)
    assert reversed_card.evaluate("(card) => card.scrollWidth <= card.clientWidth + 1")
    reversed_card.evaluate("(card) => card.remove()")
    audit = payment.locator(".payment-audit")
    expect(audit.locator("ol")).to_be_hidden()
    audit.locator("summary").click()
    expect(audit.locator("ol")).to_be_visible()
    expect(audit.locator("ol")).to_contain_text("Synthetic correction")
    audit.locator("summary").click()
    assert tab.evaluate("requests.length") == 0
    print("PASS sage payment styling, aligned amounts, responsive layout at four widths, reversed payment and audit disclosure")
    edit = tab.locator(".payment-card .payment-edit-actions")
    summary = edit.locator("summary")
    correct = edit.get_by_role("button", name="Correct Payment")
    expect(summary).to_have_text("Edit")
    expect(correct).to_be_hidden()
    assert 44 <= summary.bounding_box()["height"]
    assert summary.bounding_box()["width"] < 150
    summary.focus()
    summary.press("Enter")
    expect(correct).to_be_visible()
    assert tab.evaluate("requests.length") == 0
    correct.focus()
    correct.press("Enter")
    expect(tab.locator("#payment-dialog")).to_be_visible()
    expect(tab.locator("#payment-title")).to_have_text("Correct Payment")
    expect(tab.locator("#reverse-payment")).to_be_visible()
    assert tab.evaluate("requests.length") == 0
    tab.locator("#close-payment").click()
    expect(correct).to_be_hidden()
    expect(summary).to_be_focused()
    print("PASS compact payment edit disclosure, keyboard navigation, and correction dialog")
    edit_context.close()

    # Category management uses the same real HTML and CSS, synthetic rows and
    # two fixture roles. No live database or Storage requests are made.
    category_context = browser.new_context(service_workers="block", viewport={"width": 320, "height": 760})
    category_context.route("**/*", lambda route: route.fulfill(
        body=styled_html, content_type="text/html"
    ) if route.request.url == origin + "?manual" else route.abort())
    tab = category_context.new_page()
    sign_in(tab)
    tab.locator('[data-page="add-page"]').click()
    dropdown = tab.locator("#category")
    expect(dropdown.locator('option[value="3"]')).to_have_count(0)
    tab.locator("#description").fill("Unsubmitted draft")
    tab.locator("#amount").fill("4.25")
    dropdown.select_option("1")
    dropdown.select_option("__add_category__")
    expect(tab.locator("#category-dialog")).to_be_visible()
    expect(tab.locator("#category-name")).to_be_focused()
    tab.locator("#category-name").fill("  Garden   supplies  ")
    tab.locator("#category-save").click()
    expect(tab.locator("#category-dialog")).to_be_hidden()
    expect(dropdown.locator("option:checked")).to_have_text("Garden supplies")
    expect(tab.locator("#description")).to_have_value("Unsubmitted draft")
    expect(tab.locator("#amount")).to_have_value("4.25")
    expect(dropdown).to_be_focused()
    assert tab.evaluate("syntheticPurchases.length === 1 && requests.length === 0 && receiptCalls.length === 0")

    tab.locator("#manage-categories").click()
    dialog = tab.locator("#category-dialog")
    expect(dialog).to_be_visible()
    row = dialog.locator(".category-row").filter(has_text="Garden supplies")
    row.get_by_role("button", name="Rename").click()
    expect(tab.locator("#category-rename-help")).to_be_visible()
    tab.locator("#category-name").fill("Garden")
    tab.locator("#category-save").click()
    row = dialog.locator(".category-row").filter(has_text="Garden")
    expect(row).to_be_visible()
    row.get_by_role("button", name="Archive").click()
    expect(row.get_by_role("button", name="Restore")).to_be_visible()
    dialog.locator("#category-add").click()
    tab.locator("#category-name").fill("GARDEN")
    tab.locator("#category-save").click()
    expect(tab.locator("#category-message")).to_contain_text("already exists")
    tab.locator("#category-close").click()
    row.get_by_role("button", name="Restore").click()
    expect(row.get_by_role("button", name="Archive")).to_be_visible()

    household = dialog.locator(".category-row").filter(has_text="Household")
    household.get_by_role("button", name="Archive").click()
    expect(household.get_by_role("button", name="Restore")).to_be_visible()
    tab.locator("#category-close").click()
    expect(dropdown.locator('option[value="1"]')).to_have_count(0)
    tab.locator('[data-page="history-page"]').click()
    purchase = tab.locator(".purchase-card:not(.payment-card)")
    expect(purchase).to_contain_text("Household")
    purchase.get_by_role("button", name="Edit").click()
    expect(dropdown.locator("option:checked")).to_have_text("Household (archived)")
    tab.locator("#description").fill("Edited archived purchase")
    tab.locator('#purchase-form button[type="submit"]').click()
    expect(tab.locator("#purchase-message")).to_contain_text("Purchase saved successfully")
    assert tab.evaluate("syntheticPurchases[0].category_id === 1")
    expect(dropdown.locator('option[value="1"]')).to_have_count(0)

    # Simulate a competing rename after the manager loaded its snapshot.
    tab.locator("#manage-categories").click()
    row = dialog.locator(".category-row").filter(has_text="Garden")
    row.get_by_role("button", name="Rename").click()
    tab.evaluate("syntheticCategories.find(row => row.name === 'Garden').name = 'Peer rename'")
    tab.locator("#category-name").fill("Stale rename")
    tab.locator("#category-save").click()
    expect(tab.locator("#category-message")).to_contain_text("changed in another session")
    assert tab.evaluate("syntheticCategories.some(row => row.name === 'Peer rename')")
    tab.locator("#category-close").click()
    tab.locator("#category-close").click()
    assert tab.evaluate("document.documentElement.scrollWidth <= innerWidth")
    tab.close()

    # Member (not administrator) has the same controls. Verify legacy rollout
    # fallback separately: no management button when the column is absent.
    tab = category_context.new_page()
    tab.goto(origin + "?manual", wait_until="domcontentloaded")
    tab.evaluate("""syntheticUser = 'b';
        document.querySelector('#login-form').dispatchEvent(new Event('submit', {cancelable: true}))""")
    expect(tab.locator("#app-screen")).to_be_visible()
    expect(tab.locator("#manage-categories")).to_be_visible()
    tab.locator("#category").select_option("__add_category__")
    tab.locator("#category-name").fill("Member category")
    tab.locator("#category-save").click()
    expect(tab.locator("#category-dialog")).to_be_hidden()
    expect(tab.locator("#category option:checked")).to_have_text("Member category")
    tab.locator("#manage-categories").click()
    row = tab.locator(".category-row").filter(has_text="Member category")
    row.get_by_role("button", name="Archive").click()
    expect(row.get_by_role("button", name="Restore")).to_be_visible()
    tab.close()
    tab = category_context.new_page()
    tab.goto(origin + "?manual", wait_until="domcontentloaded")
    tab.evaluate("""categorySchemaAvailable = false;
        document.querySelector('#login-form').dispatchEvent(new Event('submit', {cancelable: true}))""")
    expect(tab.locator("#app-screen")).to_be_visible()
    expect(tab.locator("#manage-categories")).to_be_hidden()
    expect(tab.locator('#category option[value="__add_category__"]')).to_have_count(0)
    expect(tab.locator('#category option[value="1"]')).to_have_text("Household")
    print("PASS category creation, draft preservation, duplicate handling, rename, archive/restore, archived history/edit, stale update, member controls and legacy fallback")
    category_context.close()
    browser.close()
