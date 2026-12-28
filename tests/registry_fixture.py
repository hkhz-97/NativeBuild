"""A disposable OCI registry on localhost with injectable faults. Test use only."""
import base64
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import threading
from urllib.parse import parse_qs, urlsplit

PASSWORD = "registry-secret-value"


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


class Registry:
    def __init__(self, auth=None):
        self.auth, self.blobs, self.tags, self.manifests = auth, {}, {}, {}
        self.log, self.sent, self.tokens, self.faults = [], 0, set(), {}
        self.denied, self.uses, self.before = set(), None, {}
        self.cdn, self.leaks = None, []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.server.daemon_threads = True
        self.server.handle_error = lambda *_: None
        self.host = f"localhost:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def calls(self, method):
        return [path for name, path in self.log if name == method]

    def put(self, tag, manifest):
        raw = manifest if isinstance(manifest, bytes) else json.dumps(manifest).encode()
        self.manifests[sha(raw)] = raw
        self.tags[tag] = sha(raw)
        return sha(raw)

    def handler(registry):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def reply(self, status, body=b"", **headers):
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key.replace("_", "-"), value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)

            def allowed(self):
                given = self.headers.get("Authorization", "")
                if registry.auth is None:
                    return True
                if registry.auth == "basic":
                    challenge = 'Basic realm="test"'
                    ok = given == "Basic " + base64.b64encode(f"user:{PASSWORD}".encode()).decode()
                else:
                    realm = registry.faults.get("realm", f"http://{registry.host}/token")
                    challenge = f'Bearer realm="{realm}",service="test"'
                    token = given.removeprefix("Bearer ")
                    ok = token in registry.tokens
                    if ok and registry.uses is not None:
                        registry.uses -= 1
                        if registry.uses <= 0:
                            registry.tokens.clear()
                            registry.uses = None
                if not ok:
                    self.rfile.read(int(self.headers.get("Content-Length", 0)))
                    self.reply(401, WWW_Authenticate=challenge)
                return ok

            def serve(self):
                method, path = self.command, self.path
                registry.log.append((method, path))
                if path.startswith("/cdn/"):
                    registry.leaks.append(self.headers.get("Authorization"))
                    return self.reply(200, registry.cdn.blobs[path.rsplit("/", 1)[1]])
                if path.startswith("/token"):
                    if self.headers.get("Authorization") != "Basic " + base64.b64encode(f"user:{PASSWORD}".encode()).decode():
                        return self.reply(401)
                    token = f"token-{len(registry.log)}"
                    registry.tokens.add(token)
                    return self.reply(200, json.dumps(dict(token=token)).encode())
                if not self.allowed():
                    return None
                if path == "/v2/":
                    return self.reply(200)
                if path.split("/")[2] in registry.denied:
                    return self.reply(403)
                if hook := registry.before.pop((method, path.split("/")[-2]), None):
                    hook()
                if found := re.fullmatch(r"/v2/.+/manifests/(.+)", path):
                    return self.manifest(method, found[1])
                if path.endswith("/blobs/uploads/") and method == "POST":
                    base = registry.faults.get("upload", "")
                    return self.reply(202, Location=f"{base}{path}session?state=a%3D")
                if "/blobs/uploads/session" in path and method == "PATCH":
                    parts = []
                    if size := self.headers.get("Content-Length"):
                        parts.append(self.rfile.read(int(size)))
                    else:
                        while size := int(self.rfile.readline(), 16):
                            parts.append(self.rfile.read(size))
                            self.rfile.readline()
                        self.rfile.readline()
                    data = b"".join(parts)
                    registry.sent += len(data)
                    registry.blobs[sha(data)] = data
                    return self.reply(202, Location=path)
                if "/blobs/uploads/session?" in path and method == "PUT" and not int(self.headers["Content-Length"]):
                    known = parse_qs(urlsplit(path).query)["digest"][0] in registry.blobs
                    return self.reply(201 if known else 400)
                if "/blobs/uploads/session?state=a%3D&digest=" in path and method == "PUT":
                    size = int(self.headers["Content-Length"])
                    if registry.faults.pop("drop_upload", None):
                        self.rfile.read(size // 2)
                        self.close_connection = True
                        return self.connection.close()
                    data = self.rfile.read(size)
                    registry.sent += size
                    if sha(data) != path.rsplit("=", 1)[1]:
                        return self.reply(400)
                    registry.blobs[sha(data)] = data
                    return self.reply(201)
                digest = path.rsplit("/", 1)[1]
                if digest not in registry.blobs:
                    return self.reply(404)
                if method == "GET" and registry.cdn:
                    return self.reply(307, Location=f"http://{registry.cdn.host}/cdn/{digest}")
                return self.reply(200, registry.faults.get("blob", lambda data: data)(registry.blobs[digest]))

            def manifest(self, method, name):
                if method == "PUT":
                    data = self.rfile.read(int(self.headers["Content-Length"]))
                    registry.put(name, data)
                    return self.reply(201)
                digest = registry.tags.get(name, name)
                if digest not in registry.manifests:
                    return self.reply(404)
                data = registry.manifests[digest]
                return self.reply(200, registry.faults.get("manifest", lambda raw: raw)(data),
                                  Docker_Content_Digest=digest)

            do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = serve

        return Handler
