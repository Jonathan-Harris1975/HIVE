"""Evidence-based routine Renovate dependency admission; no execution of PR code.

Only existing package version updates and their generated locks are admitted.
Changes to scripts, registry/source, lifecycle hooks, package identity, major
versions, governance, permissions, security overrides or model gateway pins
stay outside this lane. The trusted caller still requires all exact-head CI,
dependency review, scanner and release gates.
"""
from __future__ import annotations

import base64
import json
import re
from urllib.parse import quote

SHA = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"([0-9]+)\.([0-9]+)(?:\.([0-9]+))?")
SPEC = re.compile(r"([~^]?)([0-9]+\.[0-9]+(?:\.[0-9]+)?)")
PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9_.-]*)(\[[A-Za-z0-9_,.-]+\])?==([0-9]+\.[0-9]+(?:\.[0-9]+)?)(?:\s*\\)?")
HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})(?:\s*\\)?")
PROTECTED = {"litellm", "headroom-ai"}
NPM_SECTIONS = {"dependencies", "devDependencies", "optionalDependencies", "peerDependencies"}
PYTHON_INPUTS = {
    "HIVE": {"requirements.in": "requirements.txt"},
    "RAMS": {"requirements.in": "requirements-runtime.lock", **{
        f"requirements-{k}.in": f"requirements-{k}.txt"
        for k in ("bootstrap", "build", "dev", "lock-tools")
    }},
    "jonathan-harris-website": {"requirements.in": "requirements.txt"},
}
PYTHON_EXTRA_LOCKS = {"HIVE": {"requirements-dev.txt"}, "jonathan-harris-website": {"requirements-audit.txt"}}
BLOCKING = {"dependency:manual", "autonomy:human-hold", "autonomy:council-freeze",
            "autonomy:obsolete", "autonomy:superseded", "do-not-merge", "hold",
            "needs-manual-review", "needs-human-review"}


def version(value):
    if not isinstance(value, str):
        return None
    m = VERSION.fullmatch(value)
    return tuple(int(x or 0) for x in m.groups()) if m else None


def upgrade(old, new):
    a, b = version(old), version(new)
    return a is not None and b is not None and a[0] == b[0] and b > a


def spec_upgrade(old, new):
    a, b = SPEC.fullmatch(old), SPEC.fullmatch(new)
    return bool(a and b and a[1] == b[1] and upgrade(a[2], b[2]))


def same_keys_updates(before, after):
    if not isinstance(before, dict) or not isinstance(after, dict) or before.keys() != after.keys():
        return False
    return all(a == after[k] or (
        isinstance(a, str) and isinstance(after[k], str) and spec_upgrade(a, after[k])
    ) for k, a in before.items())


def load_json(text):
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("duplicate JSON key")
            result[k] = v
        return result
    value = json.loads(text, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError("expected JSON object")
    return value


def manifest_update(before, after):
    """Only existing dependency ranges and exact same-major Node version may change."""
    if before.keys() != after.keys():
        return False
    for k, a in before.items():
        b = after[k]
        if a == b:
            continue
        if k in NPM_SECTIONS:
            if not same_keys_updates(a, b):
                return False
        elif k == "engines":
            if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys():
                return False
            if any(a[x] != b[x] and (x != "node" or not upgrade(a[x], b[x])) for x in a):
                return False
        else:
            return False
    return True


def registry_entry(path, item):
    if not isinstance(item, dict) or item.get("link") or not version(item.get("version")):
        return False
    name = path.rsplit("node_modules/", 1)[-1]
    if not re.fullmatch(r"(?:@[a-z0-9_.-]+/)?[a-z0-9_.-]+", name):
        return False
    expected = f"https://registry.npmjs.org/{name}/-/{name.rsplit('/', 1)[-1]}-{item['version']}.tgz"
    integrity = item.get("integrity", "")
    if item.get("resolved") != expected or not re.fullmatch(r"sha512-[A-Za-z0-9+/]+={0,2}", integrity):
        return False
    try:
        return len(base64.b64decode(integrity[7:], validate=True)) == 64
    except ValueError:
        return False


def npm_lock_update(before, after, manifest):
    if before.keys() != after.keys() or before.get("lockfileVersion") != 3:
        return False
    if any(before[k] != after[k] for k in before if k != "packages"):
        return False
    a, b = before.get("packages"), after.get("packages")
    if not isinstance(a, dict) or not isinstance(b, dict) or a.keys() != b.keys() or "" not in a:
        return False
    if not manifest_update(a[""], b[""]):
        return False
    if any(b[""].get(k, {}) != manifest.get(k, {}) for k in NPM_SECTIONS | {"engines"}):
        return False
    allowed_metadata = NPM_SECTIONS | {"version", "resolved", "integrity", "license", "engines"}
    for path, old in a.items():
        if path == "" or old == b[path]:
            continue
        new = b[path]
        if not registry_entry(path, old) or not registry_entry(path, new):
            return False
        if not upgrade(old["version"], new["version"]) or old["integrity"] == new["integrity"]:
            return False
        if any(old.get(k) != new.get(k) for k in old.keys() | new.keys() if k not in allowed_metadata):
            return False
        # New dependency edges or changed source/range syntax require review.
        for k in NPM_SECTIONS:
            if not same_keys_updates(old.get(k, {}), new.get(k, {})):
                return False
    return True


def requirements(text):
    """Parse pinned requirements and hash continuations; refuse source/directive edits."""
    pins, directives = {}, []
    current = None
    continuation = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            if continuation:
                raise ValueError("unfinished hash continuation")
            continue
        pin, digest = PIN.fullmatch(line), HASH.fullmatch(line)
        if pin and not continuation:
            name = re.sub(r"[-_.]+", "-", pin[1].lower())
            if name in pins:
                raise ValueError("duplicate requirement")
            current = name
            pins[name] = (pin[2] or "", pin[3], set())
            continuation = line.endswith("\\")
        elif digest and continuation and current:
            if digest[1] in pins[current][2]:
                raise ValueError("duplicate hash")
            pins[current][2].add(digest[1])
            continuation = line.endswith("\\")
        elif not continuation and re.fullmatch(r"-(?:r|c)\s+requirements[-a-z.]*\.(?:txt|in|lock)", line):
            directives.append(line)
            current = None
        else:
            raise ValueError("unsupported requirement syntax")
    if continuation:
        raise ValueError("unfinished requirement")
    return pins, directives


def requirements_update(before, after):
    a, da = requirements(before)
    b, db = requirements(after)
    if da != db or a.keys() != b.keys() or not a:
        return False
    for name, (extras, old, hashes) in a.items():
        e, new, new_hashes = b[name]
        if extras != e:
            return False
        if old == new:
            if hashes != new_hashes:
                return False
        elif name in PROTECTED or not upgrade(old, new) or bool(hashes) != bool(new_hashes) or (hashes and hashes == new_hashes):
            return False
    return True


def lock_consistent_with_input(input_pins, lock_pins):
    """A generated lock must pin every declared direct dependency to the same version.

    ``requirements_update`` only proves each file changed by an acceptable same-major
    bump on its own; it never proves the regenerated lock still reflects the declared
    input. Without this check an input bump of one package could be paired with an
    unrelated lock bump of another, admitting a lock that no longer demonstrates its
    input. Extras are compared by name only because the compiled lock is generated
    with ``--strip-extras``.
    """
    return all(name in lock_pins and lock_pins[name][1] == version
               for name, (_, version, _) in input_pins.items())


def tree(get, repo, sha):
    root = get(f"/repos/{repo}/git/commits/{sha}")["tree"]["sha"]
    result = get(f"/repos/{repo}/git/trees/{root}?recursive=1")
    if result.get("truncated"):
        raise ValueError("incomplete tree")
    return {e["path"]: e for e in result["tree"]}


def read_blob(get, repo, entry):
    if entry["type"] != "blob" or entry["mode"] != "100644":
        raise ValueError("not a regular file")
    blob = get(f"/repos/{repo}/git/blobs/{entry['sha']}")
    if blob["encoding"] != "base64" or not 0 <= blob["size"] <= 4_000_000:
        raise ValueError("unsupported blob")
    data = base64.b64decode("".join(blob["content"].split()), validate=True)
    if len(data) != blob["size"]:
        raise ValueError("incomplete blob")
    return data.decode("utf-8")


def verified_routine_dependency_update(pr, paths, get, repo, default_branch):
    labels = {x["name"] for x in pr.get("labels", [])}
    head, base = pr.get("head", {}), pr.get("base", {})
    h, b = head.get("sha", ""), base.get("sha", "")
    if (pr.get("user", {}).get("login") != "renovate[bot]" or pr.get("state") != "open"
            or pr.get("draft") or "dependency:auto-eligible" not in labels or labels & BLOCKING
            or head.get("repo", {}).get("full_name") != repo or base.get("ref") != default_branch
            or not str(head.get("ref", "")).startswith("renovate/")
            or not SHA.fullmatch(h) or not SHA.fullmatch(b) or not paths or len(paths) > 12):
        return False
    name = repo.rsplit("/", 1)[-1]
    files = set(paths)
    pairs = PYTHON_INPUTS.get(name, {})
    python_files = set(pairs) | set(pairs.values()) | PYTHON_EXTRA_LOCKS.get(name, set())
    npm_files = {"package.json", "package-lock.json", ".node-version"}
    python = bool(python_files) and files <= python_files
    npm = files <= npm_files and name in {"AIMS", "AIMS-UI", "HIVE-UI", "MAST", "IRS"}
    if not (python or npm):
        return False
    diff = get(f"/repos/{repo}/compare/{b}...{h}")
    changed = diff.get("files", [])
    if (diff.get("merge_base_commit", {}).get("sha") != b or len(changed) != len(files)
            or {x["filename"] for x in changed} != files
            or any(x.get("status") != "modified" or x.get("previous_filename") for x in changed)):
        return False
    old, new = tree(get, repo, b), tree(get, repo, h)
    # Compare complete Git trees, not just a potentially truncated patch.
    delta = {p for p in old.keys() | new.keys()
             if (old.get(p, {}).get("type") != "tree" or new.get(p, {}).get("type") != "tree")
             and (old.get(p, {}).get("sha"), old.get(p, {}).get("mode"), old.get(p, {}).get("type"))
             != (new.get(p, {}).get("sha"), new.get(p, {}).get("mode"), new.get(p, {}).get("type"))}
    if delta != files:
        return False
    def read(path, source):
        return read_blob(get, repo, source[path])
    if python:
        if any(p in files and lock not in files for p, lock in pairs.items()):
            return False
        if not all(requirements_update(read(p, old), read(p, new)) for p in files):
            return False
        # The resulting lock must stay consistent with its declared input at the
        # head tree; otherwise the pair is not a matched set and the lock no
        # longer demonstrates the input it was generated from.
        for p, lock in pairs.items():
            if p in files or lock in files:
                if not lock_consistent_with_input(requirements(read(p, new))[0], requirements(read(lock, new))[0]):
                    return False
    else:
        a, z = (load_json(read("package.json", source)) for source in (old, new))
        if not manifest_update(a, z):
            return False
        if any(a.get(k, {}) != z.get(k, {}) for k in NPM_SECTIONS) and "package-lock.json" not in files:
            return False
        if ".node-version" in new:
            if read(".node-version", new).strip() != z.get("engines", {}).get("node"):
                return False
            if ".node-version" in files and not upgrade(read(".node-version", old).strip(), read(".node-version", new).strip()):
                return False
        if "package-lock.json" in new and ("package-lock.json" in files or "package.json" in files):
            if not npm_lock_update(load_json(read("package-lock.json", old)), load_json(read("package-lock.json", new)), z):
                return False
    current = get(f"/repos/{repo}/pulls/{pr['number']}")
    current_labels = {x["name"] for x in current.get("labels", [])}
    return (current.get("state") == "open" and not current.get("draft")
            and current.get("head", {}).get("sha") == h and current.get("base", {}).get("sha") == b
            and current.get("base", {}).get("ref") == default_branch
            and "dependency:auto-eligible" in current_labels and not current_labels & BLOCKING
            and get(f"/repos/{repo}/commits/{quote(default_branch, safe='')}")["sha"] == b)
