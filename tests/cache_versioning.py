"""Check V1 release asset URLs and initialization without a hosted service.

Requires Python 3 and Node.js. This is a targeted cache/DOM-binding regression,
not a replacement for the full real-browser UI suite in tests/ui.py.
"""
import argparse
import hashlib
from html.parser import HTMLParser
from pathlib import Path
import json
import subprocess
from urllib.parse import parse_qs, urlsplit


class ReleaseHTML(HTMLParser):
    def __init__(self, text):
        super().__init__()
        self.assets = []
        self.ids = []
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.ids.append(attrs["id"])
        if tag == "script" and "src" in attrs:
            self.assets.append(attrs["src"])
        if tag == "link" and attrs.get("rel") == "stylesheet":
            self.assets.append(attrs["href"])


def git_blob_version(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()[:12]


def check_initialization(script, ids, expect_legacy_failure=False):
    # Fresh, deliberately minimal DOM: missing IDs really return null.
    # The signed-out session fixture never contacts Supabase.
    harness = r"""
const assert = require('node:assert/strict');
const vm = require('node:vm');
const input = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const bindings = new Map();
const elements = new Map(input.ids.map(id => [id, {
    addEventListener: (event, handler) => bindings.set(id + ':' + event, handler)
}]));
let reads = 0;
const context = {
    document: {
        getElementById: id => elements.get(id) || null,
        querySelectorAll: () => []
    },
    db: { auth: {
        getSession: async () => { reads++; return {data: {session: null}}; },
        signOut: async () => { throw Error('Unexpected sign-out'); }
    }}
};
(async () => {
    if (input.legacy) {
        assert.throws(() => vm.runInNewContext(input.script, context),
            /Cannot read properties of null \(reading 'addEventListener'\)/);
        assert.equal(reads, 0);
        return;
    }
    await vm.runInNewContext(input.script, context);
    assert.equal(reads, 1);
    for (const name of ['login-form:submit', 'record-payment:click',
        'payment-form:submit', 'filter-history:click', 'recover-payment:click'])
        assert.equal(typeof bindings.get(name), 'function', name);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
    subprocess.run(
        ["node", "-e", harness], check=True, text=True,
        input=json.dumps({"script": script, "ids": ids, "legacy": expect_legacy_failure}),
    )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-js", type=Path,
                        help="Optional prior-release script for a negative control")
    options = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    html = ReleaseHTML((root / "index.html").read_text())
    assert len(html.ids) == len(set(html.ids)), "Duplicate HTML IDs"
    chosen = {}
    for asset in ("app.js", "style.css"):
        matches = [url for url in html.assets if urlsplit(url).path == asset]
        assert len(matches) == 1, f"Expected exactly one {asset} reference"
        url = matches[0]
        version = git_blob_version((root / asset).read_bytes())
        assert parse_qs(urlsplit(url).query) == {"v": [version]}, (
            f"{asset} needs a content-matched URL version: {version}"
        )
        chosen[asset] = url
        print(f"PASS: {asset} has a content-matched, versioned URL")

    # A URL-keyed cache seeded with the unversioned script must not satisfy
    # the versioned request. The optional negative control uses actual V1.1.
    app = (root / "app.js").read_text()
    legacy = options.legacy_js.read_text() if options.legacy_js else (
        "document.getElementById('calculate-summary').addEventListener('click', () => {});"
    )
    cache = {"app.js": legacy, "style.css": "/* legacy stylesheet */"}
    check_initialization(cache["app.js"], html.ids, expect_legacy_failure=True)
    print("PASS: cached legacy script reproduces missing-element startup failure")
    cache.setdefault(chosen["app.js"], app)
    cache.setdefault(chosen["style.css"], (root / "style.css").read_text())
    assert cache[chosen["app.js"]] == app
    assert cache[chosen["style.css"]] == (root / "style.css").read_text()
    check_initialization(cache[chosen["app.js"]], html.ids)
    print("PASS: versioned assets avoid stale cache keys; V1.2 startup and handlers initialize")


if __name__ == "__main__":
    main()
