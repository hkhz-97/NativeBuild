"""Build disposable stack images using only the reviewed Apple worker."""
import json
from pathlib import Path
import secrets
import shutil

from check_container_run import Failure
from image_fixture import inspect_fixture
from measure_images import ROOT, TARGET, Worker


ROLES = ("db", "migrate", "api", "web", "edited")
SCRIPT = "runtime/smoke.mjs"
GUEST = ROOT / "tests/stack_guest.mjs"
DNS = ROOT / "tests/guest_dns.mjs"


def prepare(fixture, source, files, script):
    if SCRIPT not in files:
        raise Failure("Missing stack fixture entry point")
    for name in files:
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise Failure("Unexpected stack fixture path")
        dest = source / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        if name == SCRIPT:
            dest.write_text(script)
        else:
            shutil.copy2(fixture / path, dest)
        # The role directory is private. Inside the image, uid 1000 must
        # be able to read files copied as root even with a strict host umask.
        dest.chmod(0o644)


def build(home: Path, env: dict, invoke, *, discovery="system"):
    """Return verified layouts by role and the Apple identity used for each."""
    if discovery not in ("system", "addresses", "application"):
        raise Failure("Unknown discovery mode")
    worker = Worker("apple", None, "warm")
    fixture = ROOT / "fixtures/postgres-suite"
    template = GUEST.read_text()
    if any(template.count(marker) != 1 for marker in ("__NB_ROLE__", "__NB_PASSWORD__", "__NB_DISCOVERY__")):
        raise Failure("Unexpected stack guest template")
    template = template.replace("__NB_DISCOVERY__", discovery)
    roles = ROLES
    if discovery == "application":
        template = DNS.read_text() + "\n" + template
        roles += ("resolver",)
    original = worker.review(fixture, env)
    identity = original["worker_identity"]
    files = original["context"]["files"]
    password = secrets.token_hex(32)
    images = {}
    for role in roles:
        private = home / role
        private.mkdir(mode=0o700)
        source, layout = private / fixture.name, private / "layout"
        credential = password if role in ("db", "migrate", "api") else ""
        script = template.replace("__NB_ROLE__", role).replace("__NB_PASSWORD__", credential)
        prepare(fixture, source, files, script)
        plan = worker.review(source, env)
        if plan["worker_identity"] != identity or plan["context"]["files"] != files:
            raise Failure("Stack fixture or Apple worker changed before build")
        digest = invoke(["build", source, TARGET, layout, *worker.flags, "--approve", plan["approval"]], env)
        verified = json.loads(invoke(["verify-image", layout, TARGET], env))
        if digest != verified["manifest_digest"]:
            raise Failure("Stack export and verification disagree")
        inspect_fixture(layout, source, digest)
        images[role] = (layout, digest)
    return images, identity
