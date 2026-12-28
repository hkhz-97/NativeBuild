"""Validate reviewed Vitest filters and split them locally by source file size."""
import os
from pathlib import Path
import re
import stat


# Keep the pilot narrower than app_vitest::selectable. Only literal ASCII
# components can be reviewed and passed unmodified to every test-files command.
_COMPONENT = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*")
_TEST = re.compile(r"\.(?:test|spec)\.(?:[cm]?[jt]s|[jt]sx)\Z")
_CANDIDATE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?\Z")
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _excluded(name):
    # workspace::excluded_source also skips hidden metadata. Other hidden
    # directories can still contain *unselected* Vitest substring matches.
    return (name in {
        ".git", ".hg", ".svn", ".ds_store", ".nativebuild", "node_modules", "target",
        "demo-oci", ".next", ".nuxt", "out", "dist", "build", "coverage", ".cache",
        ".turbo", ".vite", ".eslintcache", ".vercel", "logs", "tmp", "test-results",
        "playwright-report", "private", "secrets", ".secrets", ".ssh", ".aws", ".gnupg",
        ".npmrc", ".yarnrc", ".yarnrc.yml", ".netrc", ".docker", ".git-credentials",
        "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "auth.json", "credentials",
        ".credentials", ".pypirc", ".kube", ".azure", ".gcloud", ".config", ".npm",
        ".pnpm-store", ".claude", ".agents", ".codex", ".cursor", ".worktrees",
        ".idea", ".vscode", ".yarn", ".swc", ".output", ".history", ".playwright",
        "service-account.json",
    } or name.startswith((".nativebuild-snapshot-", ".env", "credentials.", "secrets.",
                          ".credentials.", ".secrets."))
        or name.endswith((".env", ".log", ".tsbuildinfo", ".pem", ".p12", ".pfx",
                          ".key", ".jks", ".db", ".sqlite", ".sqlite3"))
        or any(part in name for part in (".db-", ".sqlite-", ".sqlite3-", ".log.")))


def _scan(directory, prefix, wanted, sizes, candidates):
    # Compare directory entry names exactly even on case-insensitive volumes.
    # Never open a file or follow a directory link while estimating its weight.
    with os.scandir(directory) as entries:
        for entry in entries:
            name = entry.name
            lower = name.lower()
            path = prefix + name
            if entry.is_dir(follow_symlinks=False):
                if _excluded(lower):
                    continue
                child = os.open(name, _DIRECTORY, dir_fd=directory)
                try:
                    _scan(child, path + "/", wanted, sizes, candidates)
                finally:
                    os.close(child)
            elif _CANDIDATE.search(lower):
                candidates.append(path)
                if path in wanted:
                    info = entry.stat(follow_symlinks=False)
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise ValueError("Expected regular test files without links")
                    sizes[path] = info.st_size


def select(root: Path, files: list[str], shards: int) -> list[list[str]]:
    """Return one or three disjoint selections, or fail before scheduling work."""
    if (type(shards) is not int or shards not in (1, 3) or type(files) is not list
            or not shards <= len(files) <= 512 or not isinstance(root, Path)):
        raise ValueError("Expected one or three nonempty shards and at most 512 files")
    for path in files:
        if (type(path) is not str or not _TEST.search(path)
                or any(not _COMPONENT.fullmatch(part) or _excluded(part.lower())
                       for part in path.split("/"))):
            raise ValueError("Expected literal relative Vitest source paths")
    if len({path.lower() for path in files}) != len(files):
        raise ValueError("Duplicate Vitest source path")

    sizes, candidates = {}, []
    try:
        if root.resolve(strict=True) != root.absolute():
            raise ValueError("Expected a canonical project directory")
        directory = os.open(root, _DIRECTORY)
        try:
            _scan(directory, "", set(files), sizes, candidates)
        finally:
            os.close(directory)
    except (OSError, RuntimeError):
        raise ValueError("Cannot inspect the project directory") from None
    if len(sizes) != len(files):
        raise ValueError("Missing or noncanonical Vitest source path")

    groups = [[] for _ in range(shards)]
    totals = [0] * shards
    for path in sorted(files, key=lambda p: (-sizes[p], p)):
        index = min(range(shards), key=lambda i: (totals[i], len(groups[i]), i))
        groups[index].append(path)
        totals[index] += sizes[path]

    # Vitest also searches for case-insensitive substrings. Even another
    # reviewed file is an extra match if assigned to a different process.
    for group in groups:
        selected = set(group)
        filters = [path.lower() for path in group]
        for candidate in candidates:
            if candidate not in selected:
                lower = candidate.lower()
                if any(path in lower for path in filters):
                    raise ValueError("Vitest filter matches a test outside its shard")
    return groups
