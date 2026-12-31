"""Run `nativebuild compose start` against a simulated Apple Container CLI."""
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BINARY = ROOT / "target/release/nativebuild"
RUNTIME = '''#!%s
import json, os, sys
from pathlib import Path
home = Path(os.environ["HOME"]); store = home / "runtime.json"
state = json.loads(store.read_text()) if store.exists() else dict(up=False, containers={}, volume={}, network={}, images=[], log=[])
args = sys.argv[1:]; code = 0; out = None
state["log"].append(dict(args=args, env=sorted(k for k in os.environ if k not in ("HOME", "PATH", "__CF_USER_TEXT_ENCODING", "LC_CTYPE"))))
def options(names):
    found = {}
    for i, arg in enumerate(args):
        if arg in names: found.setdefault(arg, []).append(args[i + 1])
    return found
if args[0] == "system":
    if args[1] == "start": state["up"] = True
    code = 0 if state["up"] else 1
elif args[0] == "list":
    out = list(state["containers"].values())
elif args[0] in ("volume", "network"):
    items = state[args[0]]
    if args[1] == "list": out = [dict(id=k, configuration=dict(labels=v)) for k, v in items.items()]
    elif args[1] == "create": items[args[-1]] = dict([args[3].split("=", 1)])
    else: del items[args[2]]
elif args[0] == "image":
    if args[1] == "pull": state["images"].append(args[-1])
    else: code = 0 if args[-1] in state["images"] else 1
elif args[0] == "run" and "rmdir" not in args:
    seen = options(("--label", "--name", "--publish"))
    if "--rm" in args:
        code = 3 if "fail" in args else 0
    else:
        name = seen["--name"][0]
        ports = [dict(hostPort=int(p.split(":")[1])) for p in seen.get("--publish", [])]
        state["containers"][name] = dict(status=dict(state="running", networks=[dict(ipv4Address="192.168.66.%%d/24" %% (len(state["containers"]) + 2))]),
            configuration=dict(id=name, labels=dict(l.split("=", 1) for l in seen["--label"]), publishedPorts=ports))
elif args[0] == "exec":
    code = 0 if args[1:3] == ["--env", "PGHOST=127.0.0.1"] else 1
elif args[0] == "stop": state["containers"][args[-1]]["status"]["state"] = "stopped"
elif args[0] == "delete": del state["containers"][args[-1]]
store.write_text(json.dumps(state))
if out is not None: print(json.dumps(out))
if code: print("simulated failure", file=sys.stderr)
sys.exit(code)
'''


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class ComposeDev(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        base = Path(work.name).resolve()
        self.project, self.home, tools = base / "shop", base / "home", base / "bin"
        for path in (self.project, self.home, tools):
            path.mkdir()
        (tools / "container").write_text(RUNTIME % sys.executable)
        (tools / "container").chmod(0o755)
        self.env = dict(HOME=str(self.home), PATH=f"{tools}:/usr/bin:/bin", NATIVEBUILD_HOME=str(self.home / "nb"))
        self.port = free_port()
        self.db = dict(image="postgres:18-alpine", container_name="shop", restart="always",
                       environment=dict(POSTGRES_USER="shop", POSTGRES_PASSWORD="hidden-value"),
                       ports=[f"{self.port}:5432"], volumes=["db:/var/lib/postgresql"],
                       healthcheck=dict(test=["CMD-SHELL", "pg_isready -U shop"]))
        self.write(db=self.db)

    def write(self, **services):
        (self.project / "compose.yaml").write_text(json.dumps(dict(services=services, volumes=dict(db={}))))

    def run_cli(self, *args, code=0):
        result = subprocess.run([BINARY, "compose", *args], env=self.env, cwd=self.project,
                                stdin=subprocess.DEVNULL, capture_output=True, text=True)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("hidden-value", result.stdout + result.stderr)
        return result.stdout + result.stderr

    def start(self, code=0):
        return self.run_cli("start", "--approve", json.loads(self.run_cli("start"))["approval"], code=code)

    def state(self):
        return json.loads((self.home / "runtime.json").read_text())

    def test_translates_an_ordinary_database(self):
        review = json.loads(self.run_cli("start"))
        self.assertFalse((self.home / "runtime.json").exists())
        self.assertEqual(review["services"]["db"]["ports"], [f"127.0.0.1:{self.port}"])
        self.assertEqual(len(review["notes"]), 2)
        self.assertIn("db is ready", self.start())
        state = self.state()
        run = next(row for row in state["log"] if row["args"][0] == "run" and "--detach" in row["args"])
        self.assertNotIn("hidden-value", json.dumps(state))
        self.assertEqual(run["env"], ["POSTGRES_PASSWORD", "POSTGRES_USER"])
        self.assertIn(f"127.0.0.1:{self.port}:5432", run["args"])
        self.assertTrue(any("rmdir" in row["args"] for row in state["log"]))
        self.assertIn("already running", self.start())
        self.assertEqual(json.loads(self.run_cli("status"))["services"][0]["service"], "db")
        self.write(db=dict(self.db, environment=dict(self.db["environment"], POSTGRES_DB="new")))
        self.assertIn("Starting db", self.start())
        self.run_cli("stop")
        state = self.state()
        self.assertEqual((state["containers"], state["network"], len(state["volume"])), ({}, {}, 1))

    def test_deletes_data_only_after_a_separate_review(self):
        self.start()
        review = json.loads(self.run_cli("stop", "--delete-volumes"))
        self.assertEqual(len(self.state()["containers"]), 1)
        self.run_cli("stop", "--delete-volumes", "--approve", "0" * 64, code=1)
        self.run_cli("stop", "--delete-volumes", "--approve", review["approval"])
        self.assertEqual(self.state()["volume"], {})

    def test_leaves_foreign_resources_alone(self):
        self.start()
        self.run_cli("stop")
        state = self.state()
        name = next(iter(state["volume"]))
        state["volume"][name] = {}
        (self.home / "runtime.json").write_text(json.dumps(state))
        self.assertIn("did not create it", self.start(code=1))
        self.assertEqual(self.state()["volume"], {name: {}})
        self.assertEqual(self.state()["containers"], {})

    def test_orders_jobs_and_shares_names_before_a_start(self):
        job = dict(image="tool:1", command=["migrate"], depends_on=dict(db=dict(condition="service_healthy")))
        web = dict(image="tool:1", depends_on=dict(job=dict(condition="service_completed_successfully")))
        self.write(db=self.db, job=job, web=web)
        self.start()
        runs = [row["args"] for row in self.state()["log"] if row["args"][0] == "run" and "rmdir" not in row["args"]]
        self.assertEqual([("--rm" in args, args[args.index("--name") + 1].split("-")[-1]) for args in runs],
                         [(False, "db"), (True, "job"), (False, "web")])
        mount = next(arg for arg in runs[1] if arg.endswith(":/etc/hosts:ro"))
        names = Path(mount.split(":")[0]).read_text()
        self.assertIn("192.168.66.2 db ", names)
        self.assertIn("192.168.66.3 web ", names)
        self.run_cli("stop")
        self.write(db=self.db, job=dict(job, command=["fail"]), web=web)
        self.assertIn("job failed", self.start(code=1))
        self.assertEqual(len(self.state()["containers"]), 1)

    def test_refuses_what_it_cannot_translate(self):
        for change, reason in ((dict(privileged=True), "unsupported_field"),
                               (dict(ports=["0.0.0.0:5432:5432"]), "explicit_loopback_required"),
                               (dict(ports=["5432"]), "published_port_required"),
                               (dict(volumes=["/anonymous"]), "named_volume_required"),
                               (dict(command="sh -c 'x'"), "use_a_list"),
                               (dict(environment=["NOT_SET"]), "missing_variable")):
            with self.subTest(reason=reason):
                self.write(db=dict(self.db, **change))
                blockers = json.loads(self.run_cli("start", code=1))["blockers"]
                self.assertEqual([item["code"] for item in blockers], [reason])
        self.write(db=self.db)
        with socket.create_server(("127.0.0.1", self.port)):
            self.assertIn(f"Port {self.port} is in use", self.start(code=1))
        self.assertEqual(self.state()["containers"], {})


if __name__ == "__main__":
    unittest.main()
