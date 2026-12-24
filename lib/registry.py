"""Project registry — reads ~/projects/.clanker.yaml.

write_entry/remove_entry below are THE single registry mutators (2026-07-19):
the codebase previously had three writers with two serializers and divergent
schemas (adopt vs onboard init vs onboard remove) — every mutation now goes
through one atomic, one-schema path.

load() is the reader: PyYAML in Python needs ~40 ms for the registry (import and parse),
so the parsed file is kept as JSON in $CLANKER_DATA/cache/registry.json until the
registry file changes.
"""

import json
import os
import subprocess
import time

DEFAULT_REGISTRY = os.path.expanduser("~/projects/.clanker.yaml")


def _registry_path():
    return os.environ.get("CLANKER_REGISTRY", DEFAULT_REGISTRY)


def _load_raw(path):
    if os.path.exists(path):
        import yaml
        with open(path) as f:
            return yaml.safe_load(f) or {}
    return {}


CACHE_FORM = 1           # of the cache file; a new number drops the old ones
SETTLED_S = 2.0          # s: a file that changed less than this ago may change again within one clock tick
_memo = {}               # path -> (key, JSON text)


def _key(path):
    st = os.stat(path)
    return [CACHE_FORM, path, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns]


def load(path=None):
    """The registry file as _load_raw reads it, from the cache when the file is the same
    one, unchanged (inode, size, both times). The caller owns the result: each call makes
    a new one. A registry that JSON cannot hold exactly (a date, a number as a key) is
    read with YAML every time."""
    path = os.path.abspath(path or _registry_path())
    try:
        key = _key(path)
    except OSError:
        return _load_raw(path)
    hit = _memo.get(path)
    if hit and hit[0] == key:
        return json.loads(hit[1])
    cache = os.path.join(os.environ.get("CLANKER_DATA", "/data/clanker"), "cache", "registry.json")
    try:
        with open(cache) as f:
            d = json.load(f)
        if d["key"] == key and isinstance(d["data"], dict):
            _memo[path] = (key, json.dumps(d["data"]))
            return d["data"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    data = _load_raw(path)
    try:
        text = json.dumps(data)
        exact = isinstance(data, dict) and json.loads(text) == data
    except (TypeError, ValueError):
        exact = False
    try:
        settled = time.time() - max(key[4], key[5]) / 1e9 > SETTLED_S and _key(path) == key
    except OSError:
        settled = False
    if exact and settled:
        _memo[path] = (key, text)
        try:
            if os.path.isdir(os.path.dirname(os.path.dirname(cache))):       # never makes the data dir itself
                os.makedirs(os.path.dirname(cache), exist_ok=True)
                tmp = f"{cache}.{os.getpid()}"
                with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                    json.dump({"key": key, "data": data}, f)
                os.replace(tmp, cache)
        except OSError:
            pass
    return data


def _atomic_write(path, data):
    # tmp + os.replace: a crash mid-write can never truncate the registry.
    import yaml
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True,
                       default_flow_style=False)
    os.replace(tmp, path)


def write_entry(name, entry, create_only=False):
    """Merge `entry` (dict) into projects[name]. create_only=True refuses to
    touch an existing entry (returns False — adopt's idempotence contract).
    Returns True when the file was written. Only non-None values are stored
    (no more `remote: None` rows)."""
    path = _registry_path()
    data = _load_raw(path)
    projects = data.setdefault("projects", {})
    if create_only and name in projects:
        return False
    clean = {k: v for k, v in (entry or {}).items() if v is not None}
    projects[name] = {**(projects.get(name) or {}), **clean}
    _atomic_write(path, data)
    return True


def remove_entry(name):
    """Delete projects[name]. Returns True if it existed."""
    path = _registry_path()
    data = _load_raw(path)
    projects = data.get("projects", {}) or {}
    if name not in projects:
        return False
    del projects[name]
    data["projects"] = projects
    _atomic_write(path, data)
    return True


def _head(path):
    """(branch, last commit) of the repository in `path`, as `registry list` shows them. The branch is
    in a file (a call of git for it: 2.5 ms)."""
    if not os.path.isdir(path):
        return "", "(not found)"
    if not os.path.isdir(os.path.join(path, ".git")):
        return "", "(no git)"
    ask = lambda *a: subprocess.check_output(["git", "-C", path, *a], stderr=subprocess.DEVNULL, text=True).strip()
    branch = None
    try:
        with open(os.path.join(path, ".git", "HEAD"), encoding="utf-8") as f:
            head = f.read().strip()
        if head.startswith("ref: refs/heads/") and head != "ref: refs/heads/.invalid":      # (.invalid: reftable)
            branch = head[len("ref: refs/heads/"):]
        commit = ask("log", "--oneline", "-1")[:50]
    except Exception:                        # no commit yet, or git refuses the folder
        branch, commit = None, ""
    try:
        return ask("branch", "--show-current") if branch is None else branch, commit
    except Exception:
        return "", ""


class Registry:
    def __init__(self, path=None):
        self.path = path or os.environ.get("CLANKER_REGISTRY", DEFAULT_REGISTRY)
        self.data = load(self.path)
        self._merged = None

    @property
    def projects(self):
        """Registry-file projects unioned with auto-discovered repos under the
        project roots. Registry entries are authoritative (they keep their declared
        archetype/metadata); a discovered-only repo is added with a detected
        archetype, its real path, and auto=True so new repos appear without anyone
        editing the registry by hand."""
        if self._merged is not None:
            return self._merged
        merged = dict(self.data.get("projects", {}) or {})
        try:
            from projects import scan_projects
            discovered = scan_projects()
        except Exception:
            discovered = {}
        for name, path in discovered.items():
            if name in merged:
                if isinstance(merged[name], dict):
                    merged[name].setdefault("path", path)
                continue
            arch = "unknown"
            try:
                from onboard import detect_archetype
                arch = detect_archetype(path)[0]
            except Exception:
                pass
            merged[name] = {"archetype": arch, "path": path, "auto": True}
        self._merged = merged
        return merged

    @property
    def archetypes(self):
        return self.data.get("archetypes", {})

    @property
    def defaults(self):
        return self.data.get("defaults", {})

    def get_archetype(self, name):
        p = self.projects.get(name, {})
        return p.get("archetype", "unknown")

    def get_hooks(self, name):
        arch = self.get_archetype(name)
        arch_def = self.archetypes.get(arch, {})
        return arch_def.get("hooks", [])

    def get_path(self, name):
        p = self.projects.get(name, {})
        if isinstance(p, dict) and p.get("path"):
            return p["path"]
        return os.path.expanduser(f"~/projects/{name}")

    def list_projects(self):
        print(f"{'Project':<20} {'Archetype':<12} {'Branch':<10} {'Last Commit'}")
        print("-" * 72)
        from remote import in_parallel
        names, n = sorted(self.projects.keys()), 8
        paths = [self.get_path(name) for name in names]
        heads = in_parallel(lambda k: [_head(p) for p in paths[k::n]], range(n))     # most of the time is git's
        for i, name in enumerate(names):
            arch = self.get_archetype(name)
            branch, commit = heads[i % n][i // n]
            print(f"{name:<20} {arch:<12} {branch:<10} {commit}")
