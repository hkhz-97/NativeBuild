"""Check Vitest identities across failure, incomplete coverage and recovery."""
from contextlib import contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import re
import stat
import subprocess
import sys
import time

import quick_app
from prepare_quick_app import EXPECTED_TESTS_SHA256, NODE_CACHE, regular, require
if sys.platform == "darwin":
    from measure_app import check_vitest_results, require_cold_vitest, vitest
    from measure_in_place import direct_commands
    from process_usage import measure


INTERVAL_MS = 20
AGED_CACHE_FILES = 4096
TYPE_GROUPS = 64
TYPES_PER_GROUP = 32
PROBE = Path("test/cart.test.mjs")
BASE_TESTS = (PROBE, Path("test/shipping.test.mjs"))
CACHE_TASK = "test-in-place-compile-cache"
THREADS_TASK = CACHE_TASK + "-threads"
NATIVE_TASK = THREADS_TASK + "-native-imports"
FILES_TASK = "test-files"
FILES_THREADS_TASK = "test-files-in-place-compile-cache-threads"
TEST_CLOCKS = ("open", "inputs", "before", "vitest", "after", "recheck", "report")
# Vitest keys this cache by project name. The fixture uses the unnamed project.
RESULTS = Path("vitest") / hashlib.sha1(b"", usedforsecurity=False).hexdigest() / "results.json"


class FailureTimings:
    """Track the bundled cart failure across split writes on either Vitest stream."""

    markers = dict(title=b"returns zero for an empty cart", message=b"expected +0 to be 1", summary=b"Test Files")
    overlap = max(map(len, markers.values())) - 1

    def __init__(self):
        self.tails = {}
        self.first = {}

    def __call__(self, stream, chunk, elapsed_ms):
        data = self.tails.get(stream, b"") + chunk
        self.tails[stream] = data[-self.overlap:]
        for key, marker in self.markers.items():
            if key not in self.first and marker in data:
                self.first[key] = elapsed_ms

    def report(self, inspect_ms):
        def when(*keys):
            if all(key in self.first for key in keys):
                return inspect_ms + max(self.first[key] for key in keys)
            return None

        return dict(title=when("title"), assertion=when("title", "message"), summary=when("summary"))


def check_preview(command, expected):
    lines = [line for line in command["stderr"].splitlines() if "NB_FAIL " in line]
    preview = 'NB_FAIL ["test/cart.test.mjs","cart total > returns zero for an empty cart",' \
              '"expected +0 to be 1 // Object.is equality"]'
    require(lines == ([preview] if expected else []) and "NB_FAIL " not in command["stdout"],
            "Unexpected first-failure preview for the cart assertion")


def expanded_files(module_graph=False, price_modules=False, *, batches=10) -> dict[Path, bytes]:
    """Exercise different cart quantities and prices on either side of the shipping threshold."""
    files = {}
    if module_graph:
        files[Path("src/item.mjs")] = b"export const item = (price, quantity) => ({ price, quantity });\n"
        files[Path("src/totals.mjs")] = (
            b'import { shipping, subtotal } from "./cart.mjs";\n'
            b'export function totals(items) {\n'
            b'  const total = subtotal(items);\n'
            b'  return { total, fee: shipping(total) };\n'
            b'}\n')
    for quantity in range(1, batches + 1):
        prices = list(range(100 + quantity, 2500, 100))
        lines = ['import { describe, expect, it } from "vitest";']
        if module_graph:
            batch = f"{quantity:02}"
            if price_modules:
                imports, names = [], []
                for index, price in enumerate(prices):
                    leaf = f"price-{batch}-{index:02}.mjs"
                    files[Path("src") / leaf] = f"export default {price};\n".encode()
                    names.append(f"price{index}")
                    imports.append(f'import price{index} from "./{leaf}";\n')
                imports.append(f"export const prices = [{', '.join(names)}];\n")
                files[Path(f"src/prices-{batch}.mjs")] = "".join(imports).encode()
            else:
                files[Path(f"src/prices-{batch}.mjs")] = f"export const prices = {prices};\n".encode()
            files[Path(f"src/pack-{batch}.mjs")] = f"export const quantity = {quantity};\n".encode()
            files[Path(f"src/order-{batch}.mjs")] = (
                f'import {{ prices }} from "./prices-{batch}.mjs";\n'
                f'import {{ quantity }} from "./pack-{batch}.mjs";\n'
                'import { item } from "./item.mjs";\n'
                'export const order = index => [item(prices[index], quantity)];\n').encode()
            files[Path(f"src/quote-{batch}.mjs")] = (
                f'import {{ order }} from "./order-{batch}.mjs";\n'
                'import { totals } from "./totals.mjs";\n'
                'export const quote = index => totals(order(index));\n').encode()
            lines.append(f'import {{ quote }} from "../src/quote-{batch}.mjs";')
        else:
            lines.append('import { shipping, subtotal } from "../src/cart.mjs";')
        lines.append(f'describe("cart batch {quantity}", () => {{')
        for index, price in enumerate(prices):
            cents = price * quantity
            calculate = (f"const {{ total, fee }} = quote({index});" if module_graph else
                         f"const total = subtotal([{{ price: {price}, quantity: {quantity} }}]);")
            fee = "fee" if module_graph else "shipping(total)"
            lines.extend([
                f'  it("ships {quantity} at {price} cents", () => {{',
                f'    {calculate}',
                f'    expect(total).toBe({cents});',
                f'    expect({fee}).toBe({395 if cents < 5000 else 0});',
                '  });',
            ])
        lines.append('});')
        files[Path(f"test/cart-{quantity:02}.test.mjs")] = ("\n".join(lines) + "\n").encode()
    return files


def mixed_inputs() -> dict[Path, bytes]:
    """Exercise source capture without changing which modules Vitest imports."""
    sizes = [8] * 16 + [64] * 8 + [256] * 6 + [512] * 3
    random.Random(31).shuffle(sizes)
    sizes.append(2048)
    files = {}
    for index, kib in enumerate(sizes):
        if kib == 8:
            extension, prefix, suffix = "ts", b'export const data = "', b'";\n'
        else:
            extension, prefix, suffix = "json", b'{"value":"', b'"}\n'
        letter = bytes([ord("A") + index % 26])
        body = letter * (kib * 1024 - len(prefix) - len(suffix))
        files[Path(f"src/resource-{index:02}.{extension}")] = prefix + body + suffix
    return files


def layout_inputs(layout: str) -> dict[Path, bytes]:
    """Keep the same 576 unimported inputs and vary only the directory layout."""
    files = {}
    for index in range(576):
        directory = Path("src") if layout == "flat" else Path(f"src/group-{index // 24:02}")
        line = f"export const item = {index}; //".ljust(1023, "x") + "\n"
        files[directory / f"part-{index:03}.ts"] = line.encode()
    return files


def generated_files(project, files, *, verify=None):
    """Create inputs or verify and remove them through the original directories."""
    if not files:
        return {}
    with ExitStack() as stack:
        def directory(name, parent=None):
            fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        root = directory(project)
        folders = {Path(name): directory(name, root) for name in ("src", "test")}
        groups = sorted({path.parent for path in files} - folders.keys())
        for group in groups:
            require(group.parent in (Path("src"), Path("public")) and group.name != "..",
                    "Unexpected fixture directory")
            if group.parent not in folders:
                folders[group.parent] = directory(group.parent.name, root)
            parent = folders[group.parent]
            if verify is None:
                os.mkdir(group.name, dir_fd=parent)
            folders[group] = directory(group.name, parent)
        identities = {path: os.fstat(fd) for path, fd in folders.items()}
        if verify is not None:
            for path, info in identities.items():
                require(os.path.samestat(info, verify[path]), f"Replaced fixture directory: {path}")

        for path, data in files.items():
            parent = folders[path.parent]
            if verify is None:
                fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=parent)
                with os.fdopen(fd, "wb") as file:
                    file.write(data)
                continue
            info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Expected independent file: {path}")
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as file:
                kind = "test" if path.parent == Path("test") else "module"
                if path.name.startswith(("resource-", "part-")):
                    kind = "input"
                require(os.path.samestat(info, os.fstat(fd)) and file.read(len(data) + 1) == data,
                        f"Changed generated {kind}: {path.name}")
            os.unlink(path.name, dir_fd=parent)
        if verify is not None:
            for group in groups:
                os.rmdir(group.name, dir_fd=folders[group.parent])
        return identities


def generated_type_tree(project, *, verify=None):
    """Create one disposable Next.js type tree or check every name, inode and byte."""
    error = "Unexpected generated type tree"
    require(project.resolve(strict=True) == project, error)
    identities = {}

    def check(name, fd):
        info = os.fstat(fd)
        if verify is not None:
            require(os.path.samestat(info, verify[name]), error)
        identities[name] = info
        return info

    @contextmanager
    def directory(name, parent=None, expected=None):
        if verify is None:
            os.mkdir(name, dir_fd=parent)
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            check(name, fd)
            if expected is not None and verify is not None:
                require(set(os.listdir(fd)) == set(expected), error)
            yield fd
        finally:
            os.close(fd)

    groups = [f"group-{i:03}" for i in range(TYPE_GROUPS)]
    with directory(project / ".next") as output, directory("types", output, ["app"]) as types, \
            directory("app", types, groups) as app:
        for index, group in enumerate(groups):
            first = index * TYPES_PER_GROUP
            names = [f"page-{i:04}.d.ts" for i in range(first, first + TYPES_PER_GROUP)]
            with directory(group, app, names) as folder:
                for i, name in enumerate(names, first):
                    data = f"export type Page{i} = {{ readonly slug: string }};\n".encode()
                    if verify is None:
                        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=folder)
                        with os.fdopen(fd, "wb") as file:
                            file.write(data)
                            check(name, fd)
                    else:
                        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                        with os.fdopen(fd, "rb") as file:
                            info = check(name, fd)
                            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                                    and file.read(len(data) + 1) == data, error)
    return identities


def synthetic_cache(project, *, create=False):
    """Seed a separate, unused Node version on a disposable copy or verify its contents."""
    version = "v0-synthetic-unused"
    payload = b"simulated older bytecode entry\n"
    error = "Unexpected synthetic Node cache"
    require(project.resolve(strict=True) == project, error)
    with ExitStack() as stack:
        parent = None
        for directory in (project, *NODE_CACHE.parts, version):
            if create and directory == version:
                os.mkdir(version, dir_fd=parent)
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        if not create:
            require(len(os.listdir(parent)) == AGED_CACHE_FILES, error)
        for index in range(AGED_CACHE_FILES):
            name = f"{index:08x}"
            if create:
                fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
                with os.fdopen(fd, "wb") as file:
                    file.write(payload)
            else:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(fd)
                    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                            and file.read(len(payload) + 1) == payload, error)


def repeat_count(failure, success=False):
    require(failure is False or success is False, "Choose either failing or successful edits")
    value = success if failure is False else failure
    if type(value) is bool:
        return int(value)
    require(type(value) is int and 1 <= value <= 24, "Expected 1 to 24 repeated edits")
    return value


# File count maps to the number of tests and the failed, skipped and passing
# identity digests. The two base files contribute six tests, each batch adds 24.
EXPANDED_SUITES = {
    12: (246,
         "529541a4a55592e5a4e2ce6b4df6c03280c7a60f2ab092d3f020fc28029a9ef4",
         "9a889cdbc27af28e03d9565663b22282e4b1a69f3a893d2e3a21171a4bcada94",
         "25802c4444adc37090fa633fcca8081fa2f4ffdda9396e1a261653e42eb21bfe"),
    24: (534,
         "0a0d9255b21dbf46fa5b5318b0c5f135051dd4c6eea0593d5b3b064ff99fcfae",
         "4f8a610b9994abcdcae8c43702734c5d6c15905f91211ea1e84fe6293b5e94c7",
         "81100592ad2476d9cc63cadb995199ac5fa8ece4dd3ba85dc9728a9e6849fe02"),
    48: (1110,
         "21776fce123424f5501f7aada37f251bddf2499a50e1abb66d2415bf6e03d7de",
         "027a39beab272d7ecef3143d2c0e93c2f516566cf0b2972e0332f0ca2faf4359",
         "15e11153b5d915980b3d20a9d41794a593e9c2cfadfb40a1857f9bd4c2fe634a"),
}


def scenarios(original, expanded=False, repeat_failure=False, *, repeat_success=False, single_file=False,
              suite_files=12):
    repeats = repeat_count(repeat_failure, repeat_success)
    failed = original.replace(b"expect(subtotal([])).toBe(0)", b"expect(subtotal([])).toBe(1)")
    skipped = original.replace(b'it("returns zero', b'it.skip("returns zero').replace(
        b'it("multiplies item', b'it.todo("multiplies item')
    require(len({original, failed, skipped}) == 3, "Missing cart test probes")
    # Pin paths, titles and outcomes independently of the runners. The failed file has its own digest.
    if single_file:
        total, files = 3, 1
        failed_hash = "3e8d8d0c25f288d17e69e070b043978a44525ee664525e38ceda407f9c727493"
        skipped_hash = "71e965aeafbecd9226c556ab0c3423a6218b1f40d885311462cc92b7cda0d0a3"
        fixed_hash = "4046c14b1be8c4f4e7b765d7dca0d5b854f79c57b8c08a07432954c676758ae4"
    elif expanded:
        files = suite_files
        total, failed_hash, skipped_hash, fixed_hash = EXPANDED_SUITES[files]
    else:
        total, files = 6, 2
        failed_hash = "fc22d7ce69f5cfeaa8cec0dd8341c431159a18e07ad7b7993053ea8ad4c757a3"
        skipped_hash = "afe235d5b1066ad5596ede439d515358252c2fa4a6824ab9ec20ef5fc626c288"
        fixed_hash = EXPECTED_TESTS_SHA256
    fixed = dict(total=total, passed=total, failed=0, skipped=0, todo=0, files=files,
                 pending_suites=0, skipped_files=0, identity_sha256=fixed_hash)
    failure = dict(
        fixed, passed=total - 1, failed=1, identity_sha256=failed_hash,
        nonpassing_files_sha256="fa8cbbf76025a66744d053bcbeb8c4c6fe7087feffc33f33210eba7b5c9d7d2f")
    skip = dict(fixed, passed=total - 2, skipped=1, todo=1, identity_sha256=skipped_hash)
    seed = "fixed" if repeat_success else "failed"
    for phase, contents, expected in (("failed", failed, failure), ("skipped", skipped, skip),
                                      ("fixed", original, fixed)):
        yield phase, contents, expected
        if phase == seed:
            for i in range(1, repeats + 1):
                edit = f"// Edit {i:02}\n".encode()
                if repeat_failure and repeats == 1:
                    edit = b"// Repeat the failing assertion after an edit.\n"
                yield "repeat" if i == 1 else f"repeat-{i}", contents + edit, expected


def checked_event(result, task, source, seen, workers=2, *, timing_row=None):
    start, end = map(json.loads, result["stdout"].splitlines())
    run_id = end["run_id"]
    status = "failed" if result["returncode"] else "passed"
    details = end["details"]
    selected = task in (FILES_TASK, FILES_THREADS_TASK)
    checks = end["checks"]
    if selected:
        require(checks.get("test") is None and checks.get("full") == "pending" and details.get("fallback") is None,
                "A selected Vitest file must remain an advisory check without fallback")
    require(type(run_id) is int and run_id > 0 and run_id not in seen and start["run_id"] == run_id
            and all(e["task"] == task and e["source_hash"] == source for e in (start, end))
            and start["status"] == "running" and end["status"] == checks.get("fast" if selected else "test") == status
            and end["exit_code"] == result["returncode"] and end.get("artifact") is None,
            "Expected fresh Vitest evidence for the approved source")
    seen.add(run_id)
    threaded = task in (THREADS_TASK, NATIVE_TASK, FILES_THREADS_TASK)
    require(details.get("application") is True and details.get("selection") == ("files" if selected else "all")
            and type(details.get("workers")) is int and details["workers"] == workers
            and details.get("pool", "forks") == ("threads" if threaded else "forks")
            and (details.get("native_imports") is True if task == NATIVE_TASK else "native_imports" not in details)
            and "reused_from_run_id" not in details
            and details.get("in_place", False) is (threaded or task in ("test-in-place", CACHE_TASK))
            and details.get("node_compile_cache", False) is (threaded or task == CACHE_TASK),
            f"Expected a fresh {task} run with Vitest worker limit {workers}")
    if timing_row is not None:
        if status == "passed":
            clocks = details.get("test_timings_ns")
            require(isinstance(clocks, dict) and clocks.keys() == set(TEST_CLOCKS)
                    and all(type(ns) is int and ns >= 0 for ns in clocks.values()), "Invalid test timings")
            timing_row["test_timings_ms"] = {key: clocks[key] / 1e6 for key in TEST_CLOCKS}
        else:
            require("test_timings_ns" not in details, "Unexpected test timings on failure")
    return details["tests"]


def test_window(command):
    """Split the traced command, keeping separate inspection and outer launch costs distinct."""
    stderr = command["stderr"]
    scheduler = quick_app.trace(stderr)
    prefix = "nativebuild-test-window "
    windows = [line[len(prefix):] for line in stderr.splitlines() if line.startswith(prefix)]
    require(len(windows) == 1 and scheduler["children"] == 1, "Expected one traced Vitest command")
    times = json.loads(windows[0])
    fields = ("before", "vitest", "after")
    require(isinstance(times, dict) and times.keys() == {key + "_ns" for key in fields}
            and all(type(value) is int and value >= 0 for value in times.values())
            and sum(times.values()) == scheduler["total_ns"]
            and scheduler["total_ns"] <= command["wall_ms"] * 1e6, "Invalid Vitest command timings")
    result = {key: times[key + "_ns"] / 1e6 for key in fields}
    result["outside_trace"] = command["wall_ms"] - scheduler["total_ns"] / 1e6
    return result


@contextmanager
def checkout_path(project, active):
    """Match absolute paths without sharing a runner's files or Node bytecode."""
    if active is None:
        yield project
        return

    root = project.parent
    error = "Unexpected comparison checkout location"
    require(active.parent == root and root.resolve(strict=True) == root, error)
    original = project.lstat()
    require(stat.S_ISDIR(original.st_mode) and not os.path.lexists(active), error)
    project.rename(active)
    try:
        yield active
    finally:
        require(root.resolve(strict=True) == root and not os.path.lexists(project)
                and os.path.samestat(original, active.lstat()), error)
        active.rename(project)


def reset_vite(project, temp):
    # Move only the known caches into this phase's private directory, after validating the checkout.
    for name in (".vite", ".vite-temp"):
        path = project / "node_modules" / name
        if os.path.lexists(path):
            require(path.resolve(strict=True) == path and path.is_dir() and temp.resolve(strict=True) == temp
                    and not os.path.lexists(temp / name), "Unexpected Vitest cache location")
            path.rename(temp / name)


def prior_results(cache, generated, *, single_file=False, failed=True):
    """Keep only the preceding run's scheduling hints, never a Vite transform cache."""
    error = "Unexpected Vitest results cache"
    require(cache.resolve(strict=True) == cache, error)
    with ExitStack() as stack:
        parent = None
        for directory, child in zip((cache, *RESULTS.parts[:-1]), RESULTS.parts):
            parent = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
            require(os.listdir(parent) == [child], error)
        info = os.stat(RESULTS.name, dir_fd=parent, follow_symlinks=False)
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= 16384, error)
        fd = os.open(RESULTS.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            require(os.path.samestat(info, os.fstat(fd)), error)
            data = file.read(16385)
            require(len(data) == info.st_size, error)
    record = json.loads(data)
    version = json.loads(quick_app.fixture.template()["package.json"])["devDependencies"]["vitest"]
    require(isinstance(record, dict) and record.keys() == {"version", "results"} and record["version"] == version
            and isinstance(record["results"], list), error)
    if single_file:
        expected = {f":{PROBE}"}
    else:
        expected = {":" + name for name in quick_app.fixture.SOURCES if name.endswith(".test.mjs")}
        expected.update(f":{path}" for path in generated if path.parent == Path("test"))
    for pair in record["results"]:
        require(isinstance(pair, list) and len(pair) == 2, error)
        name, result = pair
        require(isinstance(name, str) and name in expected and isinstance(result, dict)
                and result.keys() == {"duration", "failed"} and result["failed"] is (failed and name == f":{PROBE}")
                and type(result["duration"]) in (int, float) and 0 <= result["duration"] < float("inf"), error)
        expected.remove(name)
    require(not expected, error)
    return data


def launches(cases, names):
    # Rotate first position. Reverse every other block of three edits so each
    # runner leads, follows and finishes equally often in a six-edit block.
    for index, case in enumerate(cases):
        offset = index % len(names)
        order = names[offset:] + names[:offset]
        if index and ((index - 1) // len(names)) % 2:
            order.reverse()
        for name in order:
            yield index, case, name


def repeat_summary(edits, samples):
    """Summarize matched edits separately from cold startup and recovery."""
    from measure_scheduler import distribution
    from measure_workflow import paired_summary
    from process_usage import usage

    runners = {}
    for name, live in samples.items():
        rows = [edit[name] for edit in edits]
        totals = [row["total_ms"] for row in rows]
        result = dict(total_ms=distribution(totals), usage=usage(live), sample_count=len(live),
                      missed_samples=sum(row["missed_samples"] for row in rows),
                      unsampled_commands=sum(row["unsampled_commands"] for row in rows))
        if "failure_timings_ms" in rows[0]:
            markers = [row["failure_timings_ms"]["assertion"] for row in rows]
            result["assertion_ms"] = distribution(markers) if None not in markers else None
        if name != "nativebuild":
            deltas = [edit["nativebuild"]["total_ms"] - elapsed for edit, elapsed in zip(edits, totals)]
            result["nativebuild_minus_reference_ms"] = dict(paired_summary(deltas), faster=sum(d < 0 for d in deltas))
        runners[name] = result
    return runners


def run(binary: Path, source: Path, compare=False, *, in_place=False, compile_cache=False,
        inline=False, threads=False, expanded=False, module_graph=False, native_imports=False, workers=2,
        repeat_failure=False, repeat_success=False, single_file=False, public_assets=False, aged_cache=False,
        selected_files=None, generated_types=False) -> dict:
    require(type(workers) is int and 1 <= workers <= 4, "Expected 1 to 4 Vitest workers")
    require(not compile_cache or in_place, "Node compile cache requires in-place tests")
    require(not generated_types or (compile_cache and expanded),
            "Generated types require expanded in-place tests with a Node compile cache")
    require(not threads or compile_cache, "Vitest threads require a Node compile cache")
    require(type(module_graph) is bool or module_graph in ("prices", "mixed", "flat", "nested"), "Unknown module graph")
    require(not native_imports or (module_graph and threads), "Native imports require the module graph and threads")
    require(not inline or in_place, "Inline review requires in-place tests")
    require(not single_file or (not expanded and not module_graph and (not in_place or threads)),
            "Single-file checks require the base fixture and isolated snapshots or cached in-place threads")
    selected = (PROBE,) if single_file else ()
    if selected_files is not None:
        require(type(selected_files) is int and selected_files in (1, 2) and expanded and threads
                and not single_file and not module_graph,
                "Select one or two files on the expanded fixture with cached in-place threads")
        selected = BASE_TESTS[:selected_files]
    require(not public_assets or single_file, "Public assets require a single-file check")
    repeats = repeat_count(repeat_failure, repeat_success)
    require(not repeats or in_place, "Repeating an edit requires in-place tests")
    require(not aged_cache or (single_file and repeats), "Aged cache requires repeated single-file tests")
    trace = in_place and os.environ.get("NATIVEBUILD_MEASURE_SCHEDULER") == "1"
    started = time.monotonic()
    task = "test-in-place" if in_place else "test"
    if compile_cache:
        task = THREADS_TASK if threads else CACHE_TASK
    if native_imports:
        task = NATIVE_TASK
    if selected:
        task = FILES_THREADS_TASK if in_place else FILES_TASK
    preview = task in (THREADS_TASK, NATIVE_TASK)
    rows, seen, approvals, hashes = {}, set(), set(), set()
    with quick_app.checkout(binary, source) as (binary, node, project, root):
        projects, npm = quick_app.focused_projects(project, root, compare, ("vitest",))
        names = list(projects)

        def invoke(*args, reply=None, observe=None):
            return measure(args, cwd, env, timeout=60, interval=INTERVAL_MS / 1000,
                           stdin=None if reply else subprocess.DEVNULL, reply=reply, observe=observe)

        def approve(line):
            nonlocal digest
            tasks = json.loads(line)["tasks"]
            require(task in tasks, f"The CLI did not offer {task} for the test fixture")
            plan = tasks[task]
            token, digest = plan["approval"], plan["source_hash"]
            require(all(re.fullmatch("[0-9a-f]{64}", s) for s in (token, digest))
                    and token not in approvals and digest not in hashes and plan["install"] is False
                    and plan["application"] is True and plan["database"] is False
                    and plan.get("pool", "forks") == ("threads" if threads else "forks")
                    and (plan.get("native_imports") is True if native_imports else "native_imports" not in plan)
                    and plan.get("in_place", False) is in_place
                    and plan.get("node_compile_cache", False) is compile_cache,
                    f"Expected a new {task} approval without installation")
            if preview:
                require("first-failure preview on stderr" in plan.get("command", ""),
                        "Rebuild NativeBuild for a matching Vitest failure reporter")
            if native_imports:
                regular_plan = tasks.get(THREADS_TASK, {})
                require(regular_plan.get("source_hash") == digest and "native_imports" not in regular_plan
                        and re.fullmatch("[0-9a-f]{64}", regular_plan.get("approval", ""))
                        and regular_plan["approval"] != token, "Expected distinct native import approval")
            approvals.add(token)
            hashes.add(digest)
            return token

        original = regular(project / PROBE)
        expanded = expanded or bool(module_graph)
        generated = expanded_files(bool(module_graph), price_modules=module_graph == "prices") if expanded else {}
        if module_graph == "mixed":
            generated.update(mixed_inputs())
        if module_graph in ("flat", "nested"):
            generated.update(layout_inputs(module_graph))
        if public_assets:
            generated = {Path("public") / path.relative_to("src").with_suffix(".txt"): data
                         for path, data in layout_inputs("nested").items()}
        retained, type_trees = {}, {}
        active = root / "work" if compare and in_place and compile_cache else None
        # Selected runs keep the entire expanded fixture on disk, but only the
        # requested base tests may appear in reports or scheduling hints.
        cases = list(scenarios(original, expanded and not selected, repeat_failure,
                               repeat_success=repeat_success, single_file=len(selected) == 1))
        edits = {i for i, (phase, _, _) in enumerate(cases) if phase.startswith("repeat")}
        selection = [arg for path in selected for arg in ("--file", str(path))]
        samples = {name: [] for name in names}
        for index, (phase, contents, expected), name in launches(cases, names):
            with checkout_path(projects[name], active) as cwd:
                env = quick_app.focused_env(node, root, name, phase)
                temp = Path(env["TMPDIR"])
                require_cold_vitest(cwd)
                extra = {}
                if index in edits:
                    cache = cwd / "node_modules/.vite"
                    cache.mkdir()
                    (cache / RESULTS).parent.mkdir(parents=True)
                    with (cache / RESULTS).open("xb") as file:
                        file.write(retained.pop(name))
                    extra["prior_vitest_results"] = True
                if compile_cache:
                    files = quick_app.fixture.validate_sources(cwd, node_compile_cache=index > 0)
                    extra["node_compile_cache_present"] = files > 0
                    if aged_cache and index == 1:
                        synthetic_cache(cwd, create=True)
                if generated_types:
                    saved = root / f"{name}-types"
                    types = cwd / ".next/types"
                    if index:
                        require(not os.path.lexists(types), "Unexpected types before restore")
                        saved.rename(types)
                    type_trees[name] = generated_type_tree(cwd, verify=type_trees.get(name))
                directories = generated_files(cwd, generated)
                (cwd / PROBE).write_bytes(contents)
                inspection = None
                feedback = FailureTimings() if expected["failed"] else None
                if name == "nativebuild":
                    if trace:
                        env["NATIVEBUILD_MEASURE_SCHEDULER"] = "1"
                    digest = None
                    if inline:
                        flags = ["--compile-cache"] if compile_cache else []
                        if threads:
                            flags.append("--threads")
                        if native_imports:
                            flags.append("--native-imports")
                        command = invoke(binary, "test", ".", "--in-place", *flags, *selection,
                                         "--workers", str(workers), "--approve", "-",
                                         reply=lambda line: (approve(line) + "\n").encode(),
                                         observe=feedback)
                    else:
                        inspection = invoke(binary, "inspect", ".")
                        require(inspection["returncode"] == 0, "Could not inspect the test fixture")
                        token = approve(inspection["stdout"])
                        command = invoke(binary, "run", ".", task, *selection, "--approve", token,
                                         "--workers", str(workers), observe=feedback)
                    require(digest is not None, "Missing test fixture approval")
                    tests = checked_event(command, task, digest, seen, workers, timing_row=extra if trace else None)
                    if trace:
                        extra["test_window_ms"] = test_window(command)
                        if "test_timings_ms" in extra:
                            require(extra["test_window_ms"]["vitest"] == extra["test_timings_ms"]["vitest"],
                                    "Inconsistent Vitest command and test timings")
                else:
                    if compile_cache:
                        env["NODE_COMPILE_CACHE"] = str(cwd / NODE_CACHE)
                    if active is not None and name == "node":
                        # Match the CLI child's private HOME, TMPDIR and report locations.
                        env.update(HOME=str(temp), TMPDIR=str(temp))
                        output = temp / ".nativebuild" / ("app-files.json" if selected else "app-all.json")
                        output.parent.mkdir(mode=0o700)
                    else:
                        output = temp / "tests.json"
                    args = direct_commands(cwd)[0]["test"] if name == "node" else [npm, "run", "test", "--"]
                    args.extend(cwd / path for path in selected)
                    pool = ["--pool=threads", "--isolate"] if threads else []
                    if native_imports:
                        pool.append("--experimental.viteModuleRunner=false")
                    if preview:
                        # Both references use the same reporter as the approved full threaded suite.
                        reporter = output.parent / "first_failure.mjs"
                        with reporter.open("xb") as file:
                            file.write((Path(__file__).resolve().parents[1] / "src/node/first_failure.mjs").read_bytes())
                        pool.append(f"--reporter={reporter}")
                    before = time.time_ns() // 10**6
                    command = invoke(node, *args, f"--maxWorkers={workers}", "--reporter=default", "--reporter=json",
                                     f"--outputFile.json={output}", *pool, observe=feedback)
                    tests = vitest(output, before, cwd, success=command["returncode"] == 0)
                require(command["returncode"] == int(expected["failed"] > 0), f"Unexpected {name} exit in {phase}")
                check_vitest_results(expected, tests)
                if threads:
                    check_preview(command, preview and expected["failed"])
                require(regular(cwd / PROBE) == contents, "Vitest modified the test input")
                generated_files(cwd, generated, verify=directories)
                (cwd / PROBE).write_bytes(original)
                if generated_types:
                    # Preserve each runner's tree across edits, outside strict source validation.
                    generated_type_tree(cwd, verify=type_trees[name])
                    require(not os.path.lexists(saved), "Unexpected saved type tree")
                    types.rename(saved)
                files = quick_app.fixture.validate_sources(cwd, node_compile_cache=compile_cache)
                if compile_cache:
                    extra["node_compile_cache_files"] = files
                    if aged_cache and index:
                        synthetic_cache(cwd)
                if name != "nativebuild" or in_place:
                    reset_vite(cwd, temp)
                require_cold_vitest(cwd)
                if index + 1 in edits:
                    retained[name] = prior_results(temp / ".vite", {} if selected else generated,
                                                   single_file=len(selected) == 1, failed=bool(expected["failed"]))
                if repeats > 1 and index in edits:
                    if inspection:
                        samples[name].extend(inspection["samples"])
                    samples[name].extend(command["samples"])
                row = quick_app.focused_summary([command], inspection)
                if feedback is not None:
                    row["failure_timings_ms"] = feedback.report(row["inspect_ms"])
                rows.setdefault(phase, {})[name] = dict(row, exit_code=command["returncode"], tests=tests, **extra)
    report = dict(task=task, in_place=in_place, wall_ms=(time.monotonic() - started) * 1000,
                  workers=workers, interval_ms=INTERVAL_MS, rows=rows)
    if active is not None:
        report["matched_checkout_path"] = True
    if repeat_failure:
        report["repeat_failure"] = True
    if repeat_success:
        report["repeat_success"] = True
    if repeats > 1:
        repeated = [runners for phase, runners in rows.items() if phase.startswith("repeat")]
        report.update(repeat_count=repeats, repeat_summary=repeat_summary(repeated, samples))
    if trace:
        report["scheduler_trace"] = True
        for phase, runners in rows.items():
            native = runners["nativebuild"]
            print(f"{phase} NativeBuild command (ms) inspect={native['inspect_ms']:.3f} "
                  + " ".join(f"{key}={ms:.3f}" for key, ms in native["test_window_ms"].items()))
            timings = native.get("test_timings_ms")
            if timings:
                print(f"{phase} NativeBuild (ms) " + " ".join(f"{key}={ms:.3f}" for key, ms in timings.items()))
    if selected_files is not None:
        report.update(selected_files=len(selected), selected_paths=[str(path) for path in selected])
    if single_file:
        report["single_file"] = True
    if public_assets:
        report.update(public_assets=True, public_asset_files=len(generated))
    if aged_cache:
        report.update(aged_cache=True, aged_cache_files=AGED_CACHE_FILES)
    if generated_types:
        report.update(generated_types=True, generated_type_files=TYPE_GROUPS * TYPES_PER_GROUP)
    if expanded:
        report["expanded"] = True
    if module_graph:
        report["module_graph"] = True
    if module_graph == "prices":
        report["price_modules"] = True
    if module_graph == "mixed":
        report["mixed_inputs"] = True
    if module_graph in ("flat", "nested"):
        report["source_layout"] = module_graph
    if native_imports:
        report["native_imports"] = True
    if compile_cache:
        report["node_compile_cache"] = True
    if threads:
        report["pool"] = "threads"
    if inline:
        report["inline"] = True
    return report
