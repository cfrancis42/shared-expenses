"""Exercise V1 browser receipt flows against disposable GoTrue, REST, and Storage."""
import base64
import hashlib
import hmac
import json
import os
import re
from pathlib import Path
import secrets
import struct
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import urlopen
import uuid
import zlib

from playwright.sync_api import expect, sync_playwright

from combined_support import CONTAINER_LIBRARY, SCOPE_MIGRATION, enable_container_safeupdate

ROOT = Path(__file__).resolve().parents[1]
SDK = "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2.95.3/dist/umd/supabase.js"
SDK_SHA = "dc5248430f4763debf3b6219d3a195397c64d1e8d612aa2257dcaaea230bb630"
IMAGES = {
    "db": "postgres@sha256:f9cf3e1f0066f0eb0c48707d864f0ac5941e9ff454a072077d97a4d278d07d73",
    "auth": "supabase/gotrue@sha256:8b0b3f68d9a8667e183b481ff74f5d72eedc1e8b70f6bde2aab1e5d79d16df62",
    "rest": "postgrest/postgrest@sha256:b574528fe109c8343c1247155734d03df8c34b462f342dca0ccc20244fc36ef9",
    "client": "python@sha256:c5ba3deef00c7758561a0f03c26f44f10589263d40e732b8748e0d1f38f6dd89",
    "storage": "supabase/storage-api@sha256:6b5e5764f206db86a643bd1c7aa1ea49ef4151ec24b2ab058eff0dd453c3c8b5",
}
ORIGIN = "http://localhost:43117"
# On VFS, storing two full writable copies of the cached image can exhaust a
# small runner. Compact mode reads precisely that image's rootfs, then chroots
# the Node process in the unprivileged test container with a dedicated tmpfs.
COMPACT = os.environ.get("V11_STORAGE_VFS") == "1"
network = f"v11-receipts-{uuid.uuid4().hex[:10]}"
jwt_secret = secrets.token_hex(32)
password = secrets.token_urlsafe(24)
containers = []
assertions = 0


def run(command, source=None, env=None):
    return subprocess.run(command, input=source, env=env, capture_output=True,
                          check=True, timeout=90).stdout


endpoint = os.environ.get("DOCKER_HOST") or run([
    "docker", "context", "inspect", "--format", '{{(index .Endpoints "docker").Host}}'
]).decode().strip()
if not endpoint.startswith("unix://"):
    raise SystemExit("A local Docker socket is required.")
docker = ["docker", "--host", endpoint]


def launch(alias, image, variables=None, options=(), command=()):
    name = f"{network}-{alias}"
    variables = variables or {}
    args = docker + ["run", "-d", "--name", name, "--network", network,
                     "--network-alias", alias, *options]
    for key in variables:
        args.extend(["-e", key])
    run(args + [IMAGES[image], *command], env={**os.environ, **variables})
    containers.append(name)


def execute(alias, *command, source=None):
    if COMPACT and alias == "db":
        return execute("client", "chroot", "/db-image", "/usr/bin/env",
                       "PGHOST=/tmp/pg-socket", *command, source=source)
    return run(docker + ["exec", "-i", f"{network}-{alias}", *command], source)


def compact_service(image, environment, command):
    args = docker + ["exec", "-d"]
    for key in environment:
        args.extend(["-e", key])
    run(args + [f"{network}-client", "chroot", f"/{image}-image", *command],
        env={**os.environ, **environment})


def sql(statement, database="postgres"):
    return execute("db", "psql", "-XqAt", "-U", "postgres", "-v", "ON_ERROR_STOP=1",
                   "-d", database, source=statement.encode()).decode().strip()


def check(label, predicate):
    global assertions
    if not predicate:
        raise AssertionError(label)
    assertions += 1
    print(f"PASS {label}", flush=True)


def eventually(callback):
    for _ in range(100):
        try:
            if callback():
                return
        except subprocess.CalledProcessError:
            pass
        time.sleep(0.2)
    raise AssertionError("Isolated service did not become ready")


def jwt(role):
    def encode(value):
        return base64.urlsafe_b64encode(value).rstrip(b"=")
    header = encode(b'{"alg":"HS256","typ":"JWT"}')
    content = encode(json.dumps({"role": role, "exp": int(time.time()) + 3600}).encode())
    message = header + b"." + content
    signature = encode(hmac.digest(jwt_secret.encode(), message, "sha256"))
    return (message + b"." + signature).decode()


def request(service, path, *, method="GET", headers=None, body=None):
    # The sole caller is on the internal Docker network. This client does not
    # follow redirects or use proxies and never logs headers or response data.
    ports = {"auth": 9999, "rest": 3000, "storage": 5000, "recovered": 5002 if COMPACT else 5000}
    args = ["127.0.0.1" if COMPACT else service, ports[service], path, method, headers or {},
            base64.b64encode(body).decode() if body is not None else None]
    client = """
import base64
import http.client
import json
import sys

host, port, path, method, headers, body = json.load(sys.stdin)
connection = http.client.HTTPConnection(host, port, timeout=8)
try:
    connection.request(method, path, None if body is None else base64.b64decode(body), headers)
    response = connection.getresponse()
    result = [response.status, dict(response.getheaders()), base64.b64encode(response.read()).decode()]
except OSError:
    result = [0, {}, '']
finally:
    connection.close()
print(json.dumps(result))
"""
    status, result_headers, encoded = json.loads(
        execute("client", "python", "-c", client, source=json.dumps(args).encode()))
    return status, result_headers, base64.b64decode(encoded)


def post_json(service, path, data, token=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    status, _, body = request(service, path, method="POST", headers=headers,
                              body=json.dumps(data).encode())
    return status, json.loads(body) if body else {}


def register(label):
    credentials = {"email": f"{label}@synthetic.example", "password": password}
    status, _ = post_json("auth", "/signup", credentials)
    if status != 200:
        raise AssertionError(f"Synthetic signup failed (HTTP {status})")
    status, payload = post_json("auth", "/token?grant_type=password", credentials)
    if status != 200:
        raise AssertionError(f"Synthetic sign-in failed (HTTP {status})")
    return str(uuid.UUID(payload["user"]["id"])), payload["access_token"]


def vfs_image_options(image_names=("db", "auth", "rest", "storage")):
    docker_root = run(docker + ["info", "--format", "{{.DockerRootDir}}"]).decode().strip()
    options = []
    for image_name in image_names:
        digest = IMAGES[image_name]
        image, = json.loads(run(docker + ["image", "inspect", digest]))
        graph = image["GraphDriver"]
        source = graph.get("Data", {}).get("SourceDir", "")
        if (graph["Name"] != "vfs" or digest not in image["RepoDigests"]
                or not re.fullmatch(re.escape(docker_root) + r"/vfs/dir/[0-9a-f]+", source)):
            raise RuntimeError("Compact mode requires pinned immutable Docker VFS rootfs paths")
        options += [
            "--mount", f"type=bind,source={source},target=/{image_name}-image,readonly,bind-recursive=disabled",
        ]
        if image_name in ("db", "storage"):
            options += ["--tmpfs", f"/{image_name}-image/tmp:rw,exec"]
    options += [
        "--tmpfs", "/db-image/dev:rw",
        "--mount", "type=bind,source=/dev/null,target=/db-image/dev/null,bind-recursive=disabled",
    ]
    return options


def launch_db(image_names=("db", "auth", "rest", "storage")):
    if COMPACT:
        launch("client", "client", options=vfs_image_options(image_names), command=("sleep", "3600"))
        compact_service("db", {}, (
            "/bin/sh", "-ec",
            "mkdir -p /tmp/pgdata /tmp/pg-socket; chown postgres:postgres /tmp/pgdata /tmp/pg-socket; "
            "su postgres -s /bin/sh -c 'initdb -D /tmp/pgdata -A trust' > /tmp/initdb.log 2>&1; "
            "exec su postgres -s /bin/sh -c 'postgres -D /tmp/pgdata -h 127.0.0.1 -k /tmp/pg-socket "
            "-c dynamic_shared_memory_type=mmap' > /tmp/postgres.log 2>&1"
        ))
        eventually(lambda: sql("SELECT 1") == "1")
    else:
        launch("db", "db", {"POSTGRES_HOST_AUTH_METHOD": "trust"},
               options=("--tmpfs", "/var/lib/postgresql/data"))
        eventually(lambda: execute(
            "db", "sh", "-ec",
            'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U postgres && printf ready'
        ) == b"ready")


def enable_authenticator_safeupdate():
    def write_library(data):
        execute("db", "sh", "-ec",
                f"cat > {CONTAINER_LIBRARY}; chmod 755 {CONTAINER_LIBRARY}", source=data)

    return enable_container_safeupdate(write_library, sql, "authenticator")


def launch_storage(alias, database):
    options = {

        "ANON_KEY": jwt("anon"), "SERVICE_KEY": jwt("service_role"),
        "AUTH_JWT_SECRET": jwt_secret,
        "DATABASE_URL": f"postgresql://supabase_storage_admin@db:5432/{database}?sslmode=disable",
        "STORAGE_BACKEND": "file",
        "DATABASE_SEARCH_PATH": "storage,public",
        "GLOBAL_S3_BUCKET": "synthetic",
        "FILE_STORAGE_BACKEND_PATH": "/var/lib/storage",
        "TENANT_ID": "synthetic", "REGION": "local", "FILE_SIZE_LIMIT": "10485760",
        "ENABLE_IMAGE_TRANSFORMATION": "false", "STORAGE_PUBLIC_URL": ORIGIN,
    }
    if not COMPACT:
        launch(alias, "storage", options, options=("--tmpfs", "/var/lib/storage"))
        return
    options.update({
        "DATABASE_URL": f"postgresql://supabase_storage_admin@127.0.0.1:5432/{database}?sslmode=disable",
        "FILE_STORAGE_BACKEND_PATH": f"/tmp/{alias}-objects",
        "SERVER_HOST": "127.0.0.1",
        "SERVER_PORT": "5000" if alias == "storage" else "5002",
        "SERVER_ADMIN_PORT": "5001" if alias == "storage" else "5003",
    })
    compact_service("storage", options, ("/bin/sh", "-ec",
                    f'mkdir -p /tmp/{alias}-objects; cd /app; '
                    f'exec node dist/start/server.js >/tmp/{alias}.log 2>&1'))


def archive_objects(alias, source=None):
    host = "client" if COMPACT else alias
    path = f"/storage-image/tmp/{alias}-objects" if COMPACT else "/var/lib/storage"
    return execute(host, "tar", "-C", path, "-cf" if source is None else "-xf", "-", *(
        (".",) if source is None else ()), source=source)


def object_xattrs(alias, source=None):
    # The file backend stores response metadata as extended attributes.
    # BusyBox tar preserves bytes but omits those attributes.
    script = """
const { readdir } = require('node:fs/promises');
const path = require('node:path');
const xattr = require('/app/node_modules/fs-xattr');
const root = process.argv[1];
async function visit(directory, callback) {
    for (const entry of await readdir(directory, { withFileTypes: true })) {
        const file = path.join(directory, entry.name);
        if (entry.isDirectory()) await visit(file, callback);
        if (entry.isFile()) await callback(file, path.relative(root, file));
    }
}
async function main() {
    if (process.argv[2] === 'export') {
        const metadata = {};
        await visit(root, async (file, relative) => {
            const fields = {};
            for (const key of await xattr.list(file)) {
                fields[key] = (await xattr.get(file, key)).toString('base64');
            }
            metadata[relative] = fields;
        });
        process.stdout.write(JSON.stringify(metadata));
    } else {
        const chunks = [];
        for await (const chunk of process.stdin) chunks.push(chunk);
        const metadata = JSON.parse(Buffer.concat(chunks));
        await visit(root, async (file, relative) => {
            for (const [key, value] of Object.entries(metadata[relative] || {})) {
                await xattr.set(file, key, Buffer.from(value, 'base64'));
            }
        });
    }
}
main().catch(error => { console.error(error.code || error.name); process.exitCode = 1; });
"""
    mode = "export" if source is None else "import"
    if COMPACT:
        return execute("client", "chroot", "/storage-image", "node", "-e",
                       script, f"/tmp/{alias}-objects", mode, source=source)
    return execute(alias, "node", "-e", script, "/var/lib/storage", mode, source=source)


def png(red):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(
            ">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, red, 0, 0])))
            + chunk(b"IEND", b""))


def run_browser(sdk, original, replacement):
    asset_types = {"index.html": "text/html", "app.js": "application/javascript",
                   "style.css": "text/css", "icon.png": "image/png"}
    assets = {f"/{name}": (mime, (ROOT / name).read_bytes())
              for name, mime in asset_types.items()}
    assets["/"] = assets["/index.html"]
    assets["/config.js"] = (
        "application/javascript",
        f"const db = window.supabase.createClient({json.dumps(ORIGIN)}, "
        f"{json.dumps(jwt('anon'))});".encode(),
    )
    signed_hashes = []

    def route_request(route):
        target = urlsplit(route.request.url)
        if route.request.url == "https://cdn.jsdelivr.net/npm/@supabase/supabase-js@2":
            route.fulfill(body=sdk, content_type="application/javascript")
            return
        if f"{target.scheme}://{target.netloc}" != ORIGIN:
            route.abort()
            return
        if target.path in assets:
            mime, body = assets[target.path]
            route.fulfill(body=body, content_type=mime)
            return
        for prefix, service in (("/auth/v1", "auth"), ("/rest/v1", "rest"),
                                ("/storage/v1", "storage")):
            if not target.path.startswith(prefix + "/"):
                continue
            forwarded = {key: val for key, val in route.request.headers.items()
                         if key in {"authorization", "content-type", "accept", "prefer",
                                    "range", "range-unit", "x-upsert", "cache-control"}}
            path = target.path.removeprefix(prefix) + ("?" + target.query if target.query else "")
            status, headers, body = request(service, path, method=route.request.method,
                                            headers=forwarded, body=route.request.post_data_buffer)
            if status == 0:
                route.abort()
                return
            mime = next((val for key, val in headers.items() if key.lower() == "content-type"),
                        "application/octet-stream")
            if target.path.startswith("/storage/v1/object/sign/") and route.request.method == "GET":
                signed_hashes.append(hashlib.sha256(body).hexdigest())
            route.fulfill(status=status, body=body, content_type=mime)
            return
        route.abort()

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=os.environ.get("CHROMIUM", "/usr/bin/chromium"),
            args=["--disable-background-networking", "--no-proxy-server",
                  "--host-resolver-rules=MAP * ~NOTFOUND"], timeout=15000)
        context = browser.new_context(service_workers="block")
        context.route("**/*", route_request)
        page = context.new_page()
        page.goto(ORIGIN + "/", wait_until="domcontentloaded", timeout=15000)
        page.locator("#email").fill("receipt-admin@synthetic.example")
        page.locator("#password").fill(password)
        page.get_by_role("button", name="Sign In", exact=True).click()
        expect(page.locator("#app-screen")).to_be_visible(timeout=15000)

        def submit(image):
            page.locator("#receipt").set_input_files({
                "name": "synthetic.png", "mimeType": "image/png", "buffer": image
            })
            page.locator("#purchase-form button[type=submit]").click()
            expect(page.locator("#purchase-message")).to_have_text(
                "Purchase saved successfully!", timeout=15000)

        def show_receipt():
            page.get_by_role("button", name="History", exact=True).click()
            page.get_by_role("button", name="View Receipt", exact=True).click(timeout=15000)
            expect(page.locator("img.receipt-image")).to_be_visible(timeout=15000)
            page.wait_for_function("document.querySelector('img.receipt-image').naturalWidth === 1")

        page.locator("#description").fill("Synthetic receipt purchase")
        page.locator("#amount").fill("10.00")
        submit(original)
        old_key = sql("SELECT receipt_path FROM public.purchases")
        show_receipt()
        check("actual V1 upload and signed image render preserve original bytes",
              bool(old_key) and signed_hashes == [hashlib.sha256(original).hexdigest()])
        page.get_by_role("button", name="Edit", exact=True).click(timeout=15000)
        submit(replacement)
        new_key = sql("SELECT receipt_path FROM public.purchases")
        show_receipt()
        check("actual V1 replacement updates its database reference and renders replacement bytes",
              new_key != old_key and signed_hashes[-1] == hashlib.sha256(replacement).hexdigest())
        browser.close()
    return old_key, new_key


def main():
    with urlopen(SDK, timeout=20) as response:
        sdk = response.read()
    check("pinned Supabase browser SDK checksum", hashlib.sha256(sdk).hexdigest() == SDK_SHA)
    run(docker + ["network", "create", "--internal", network])
    try:
        launch_db()
        sql((ROOT / "tests/synthetic-baseline.sql").read_text())
        sql("""
            CREATE ROLE authenticator NOINHERIT LOGIN;
            GRANT anon, authenticated TO authenticator;
            ALTER ROLE service_role BYPASSRLS;
            CREATE ROLE supabase_storage_admin LOGIN CREATEROLE;
            ALTER ROLE supabase_storage_admin SET search_path TO storage, public;
            CREATE SCHEMA storage AUTHORIZATION supabase_storage_admin;
            GRANT USAGE ON SCHEMA storage TO anon, authenticated, service_role;
            GRANT CREATE ON DATABASE postgres TO supabase_storage_admin;
            GRANT anon, authenticated, service_role TO supabase_storage_admin;
            GRANT ALL ON SCHEMA auth TO supabase_storage_admin;
        """)
        sql((ROOT / "database/payments.sql").read_text())
        sql(SCOPE_MIGRATION.read_text())
        guarded = enable_authenticator_safeupdate()
        sql((ROOT / "database/v12_settlements.sql").read_text())
        database_host = "127.0.0.1" if COMPACT else "db"
        auth_options = {
            "GOTRUE_DB_DRIVER": "postgres",
            "GOTRUE_DB_DATABASE_URL":
                f"postgresql://postgres@{database_host}/postgres?sslmode=disable&search_path=auth",
            "DB_NAMESPACE": "auth", "GOTRUE_API_HOST": "127.0.0.1" if COMPACT else "0.0.0.0",
            "GOTRUE_API_PORT": "9999", "API_EXTERNAL_URL": "http://auth:9999",
            "GOTRUE_SITE_URL": "http://auth:9999", "GOTRUE_JWT_SECRET": jwt_secret,
            "GOTRUE_JWT_DEFAULT_GROUP_NAME": "authenticated",
            "GOTRUE_EXTERNAL_EMAIL_ENABLED": "true", "GOTRUE_MAILER_AUTOCONFIRM": "true",
            "GOTRUE_DB_MIGRATIONS_PATH": "/usr/local/etc/auth/migrations",
        }
        rest_options = {
            "PGRST_DB_URI": f"postgresql://authenticator@{database_host}/postgres",
            "GHCRTS": "-N2", "PGRST_DB_SCHEMAS": "public",
            "PGRST_DB_ANON_ROLE": "anon", "PGRST_JWT_SECRET": jwt_secret,
        }
        if COMPACT:
            rest_options["PGRST_SERVER_HOST"] = "127.0.0.1"
            compact_service("auth", auth_options, ("/usr/local/bin/auth",))
            compact_service("rest", rest_options, ("/bin/postgrest",))
        else:
            launch("client", "client", command=("sleep", "3600"))
            launch("auth", "auth", auth_options)
            launch("rest", "rest", rest_options)
        launch_storage("storage", "postgres")
        eventually(lambda: request("auth", "/health")[0] == 200)
        eventually(lambda: request("rest", "/rpc/v11_balance")[0] in (401, 403))
        eventually(lambda: request("storage", "/status")[0] == 200)
        sql((ROOT / "tests/storage_policies.sql").read_text())
        admin, admin_token = register("receipt-admin")
        member, member_token = register("receipt-member")
        v2_only, v2_token = register("v2-only")
        sql(f"""
            DELETE FROM public.purchases;
            DELETE FROM public.profiles;
            INSERT INTO public.profiles VALUES
                ('{admin}', 'Synthetic Admin', 'admin'), ('{member}', 'Synthetic Member', 'member');
            INSERT INTO public.v2_profiles VALUES ('{v2_only}');
        """)
        if guarded:
            status, _, failure = request("rest", "/purchases", method="PATCH", headers={
                "Authorization": f"Bearer {admin_token}", "Content-Type": "application/json"
            }, body=b'{"amount":999}')
            check("receipt app PostgREST session enforces upstream safeupdate",
                  status >= 400 and json.loads(failure)["code"] == "21000")
        original, replacement = png(10), png(200)
        old_key, new_key = run_browser(sdk, original, replacement)
        check("replacement removes the previous Storage object",
              sql("SELECT count(*) FROM storage.objects WHERE bucket_id = 'receipts'") == "1"
              and sql("SELECT name FROM storage.objects WHERE bucket_id = 'receipts'") == new_key)
        check("receipt path belongs to the synthetic uploader",
              old_key.startswith(f"{admin}/") and new_key.startswith(f"{admin}/"))
        check("private bucket rejects an unauthenticated public-object read",
              request("storage", f"/object/public/receipts/{new_key}")[0] in (400, 401, 403, 404))
        for label, token in (("anonymous", jwt("anon")), ("V2-only", v2_token)):
            status, _ = post_json("storage", f"/object/sign/receipts/{new_key}", {"expiresIn": 60}, token)
            check(f"{label} identity cannot sign the private receipt", status in (400, 401, 403, 404))
            status, _, data = request("storage", f"/object/authenticated/receipts/{new_key}",
                                      headers={"Authorization": f"Bearer {token}"})
            check(f"{label} identity cannot read private receipt bytes",
                  status in (400, 401, 403, 404) and data != replacement)
        check("V1 member receives the replacement bytes",
              request("storage", f"/object/authenticated/receipts/{new_key}",
                      headers={"Authorization": f"Bearer {member_token}"})[2] == replacement)
        status, _, _ = request("storage", f"/object/receipts/{v2_only}/attempt.png", method="POST",
                               headers={"Authorization": f"Bearer {v2_token}",
                                        "Content-Type": "image/png"}, body=original)
        check("V2-only identity cannot upload to receipts", status in (400, 401, 403, 404))
        status, _, _ = request("storage", "/object/receipts", method="DELETE",
                               headers={"Authorization": f"Bearer {member_token}",
                                        "Content-Type": "application/json"},
                               body=json.dumps({"prefixes": [new_key]}).encode())
        check("ordinary V1 member cannot delete the receipt",
              status in (200, 400, 401, 403, 404)
              and sql("SELECT count(*) FROM storage.objects WHERE bucket_id = 'receipts'") == "1")

        # No writers run during this local logical database and object capture.
        db_archive = execute("db", "pg_dump", "-U", "postgres", "-Fc", "postgres")
        object_archive = archive_objects("storage")
        object_metadata = object_xattrs("storage")
        check("receipt backup captures file backend extended attributes",
              any(json.loads(object_metadata).values()))
        if not COMPACT:
            primary_storage = f"{network}-storage"
            run(docker + ["rm", "-fv", primary_storage])
            containers.remove(primary_storage)
        sql("CREATE DATABASE recovered")
        execute("db", "pg_restore", "-U", "postgres", "--exit-on-error", "-d", "recovered",
                source=db_archive)
        launch_storage("recovered", "recovered")
        eventually(lambda: request("recovered", "/status")[0] == 200)
        archive_objects("recovered", source=object_archive)
        object_xattrs("recovered", source=object_metadata)
        restored = sql("""
            SELECT p.receipt_path FROM public.purchases p
            JOIN storage.objects o ON o.bucket_id = 'receipts' AND o.name = p.receipt_path
        """, "recovered")
        status, signed = post_json("recovered", f"/object/sign/receipts/{new_key}",
                                   {"expiresIn": 60}, admin_token)
        check("restored database purchase and Storage metadata retain the same object key",
              restored == new_key and status == 200)
        signed_path = urlsplit(signed["signedURL"])
        if not signed_path.path.startswith("/object/sign/"):
            raise AssertionError("Unexpected restored signed-object path")
        status, _, recovered = request("recovered", signed_path.path + "?" + signed_path.query)
        check("restored signed receipt bytes match source SHA-256",
              status == 200 and hashlib.sha256(recovered).digest() == hashlib.sha256(replacement).digest())
        check("restored receipt purchase retains its V1.2 entry timestamp",
              sql("SELECT count(*) FROM v11_payments.v12_purchase_entries e "
                  "JOIN public.purchases p ON p.id=e.purchase_id WHERE e.entered_at IS NOT NULL",
                  "recovered") == "1")
        print(f"{assertions} Storage, browser, and backup/restore assertions passed")
    finally:
        for name in reversed(containers):
            run(docker + ["rm", "-fv", name])
        run(docker + ["network", "rm", network])


if __name__ == "__main__":
    main()
