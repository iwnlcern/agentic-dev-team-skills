"""Staged, sealed batch driver for release-check.py."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid


class Refusal(ValueError):
    """The batch cannot proceed with the supplied input or observed state."""


# Allow the full runner to finish its 30 s Docker stop and 120 s host
# allowance before terminating the process that owns teardown.
FULL_TERMINATE_GRACE = 160
MAC_PATH = "/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"
OID = re.compile(r"[0-9a-f]{40}")
HASH = re.compile(r"[0-9a-f]{64}")
MODULE = re.compile(r"(?:relay_engine\.tests|tools\.kit_tests|tools\.release_check_sampler_tests)\.test_\w+", re.ASCII)
DEPENDS = {
    "assembly": (),
    "host-image-admission": ("assembly",),
    "entry": ("assembly", "host-image-admission", "mac-checks"),
    "mac-checks": ("assembly", "host-image-admission"),
    "full-ordinary": ("assembly", "host-image-admission", "entry", "mac-checks"),
    "native": ("assembly",),
    "report": ("assembly", "host-image-admission", "entry", "mac-checks",
               "full-ordinary", "native"),
}
DEFAULTS = {"adapter_shell": True, "mac_generator_fixture": False,
            "workers": 4, "cap_seconds": 1500, "removed_steps": [], "native_added_steps": [],
            "full_added_steps": []}


def require(ok, message):
    if not ok:
        raise Refusal(message)


def keys(value, allowed, required=(), *, where="batch"):
    require(isinstance(value, dict), f"{where} must be an object")
    extra, missing = value.keys() - allowed, set(required) - value.keys()
    require(not extra, f"unknown {where} keys: {', '.join(sorted(extra))}")
    require(not missing, f"missing {where} keys: {', '.join(sorted(missing))}")


def parse(config):
    fields = {"base", "members", "entry_modules", "kit_modules", "native_base", "native",
              "image", "differences"}
    keys(config, fields, fields)
    require(isinstance(config["base"], str) and OID.fullmatch(config["base"]), "invalid base OID")
    require(isinstance(config["image"], str) and re.fullmatch(r"sha256:[0-9a-f]{64}",
            config["image"]), "image must be pinned by ID")
    require(isinstance(config["members"], list) and config["members"], "members must be nonempty")
    members = set()
    donors = set()
    for row in config["members"]:
        k = {"name", "donor", "tree"}
        keys(row, k, k, where="member")
        name = row["name"]
        require(isinstance(name, str) and name and name not in members, "invalid or duplicate member name")
        for k in ("donor", "tree"):
            require(isinstance(row[k], str) and OID.fullmatch(row[k]), f"invalid member {k} OID")
        require(row["donor"] not in donors, "duplicate donor OID")
        members.add(name)
        donors.add(row["donor"])
    entries = config["entry_modules"]
    require(isinstance(entries, dict) and entries, "entry_modules must be a nonempty object")
    for selector, names in entries.items():
        require(MODULE.fullmatch(selector), f"invalid entry module {selector!r}")
        require(isinstance(names, list) and names and all(isinstance(name, str) and name in members
                for name in names) and len(set(names)) == len(names), f"invalid membership for {selector}")
    kit = config["kit_modules"]
    require(isinstance(kit, list) and all(isinstance(m, str) and re.fullmatch(r"test_\w+", m, re.ASCII)
                for m in kit) and len(kit) == len(set(kit)), "invalid Kit modules")
    base = config["native_base"]
    require(isinstance(base, str) and Path(base).is_absolute(), "native_base must be an absolute path")
    host = config["native"]
    keys(host, {"host", "expected"}, {"host", "expected"}, where="native")
    require(isinstance(host["host"], str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", host["host"]),
            "invalid native host alias")
    expected = host["expected"]
    fields = {"os", "python", "git", "uid"}
    keys(expected, fields, fields, where="native.expected")
    require(all(isinstance(expected[k], str) and expected[k] for k in ("os", "python", "git"))
            and type(expected["uid"]) is int and expected["uid"] > 0, "invalid expected native values")
    diff = config["differences"]
    keys(diff, DEFAULTS.keys(), where="differences")
    result = {**config, "differences": {**DEFAULTS, **diff}}
    for k in ("adapter_shell", "mac_generator_fixture"):
        require(type(result["differences"][k]) is bool, f"invalid {k}")
    for k in ("workers", "cap_seconds"):
        require(type(result["differences"][k]) is int and result["differences"][k] > 0, f"invalid {k}")
    for k in ("removed_steps", "native_added_steps", "full_added_steps"):
        named = result["differences"][k]
        require(isinstance(named, list) and all(isinstance(x, str) and x for x in named)
                and len(set(named)) == len(named), f"invalid {k}")
    return result


def unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, f"duplicate batch JSON key: {key}")
        result[key] = value
    return result


def now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_pairs)


def digest(path):
    with path.open("rb") as stream:
        sha = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()


def manifest(root, name):
    require(root.is_dir() and not root.is_symlink(), f"seal folder unavailable: {root}")
    records = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        require(not path.is_symlink(), f"seal cannot include symlink: {path}")
        if path.is_dir() or relative == name:
            continue
        require(path.is_file() and "\n" not in relative and "\r" not in relative,
                f"seal cannot include {path}")
        records[relative] = digest(path)
    require(records, f"seal folder contains no receipts: {root}")
    return records


def seal(root, name="SHA256SUMS"):
    path = root / name
    data = manifest(root, name)
    with path.open("x", encoding="utf-8") as stream:
        for name, checksum in data.items():
            stream.write(f"{checksum}  {name}\n")


def verify_seal(root, name="SHA256SUMS"):
    path = root / name
    require(path.is_file() and not path.is_symlink(), f"missing input seal: {path}")
    rows = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        checksum, separator, relative = line.partition("  ")
        require(separator and HASH.fullmatch(checksum) and relative and relative not in rows,
                f"invalid input seal row: {path}")
        rows[relative] = checksum
    require(rows == manifest(root, name), f"mismatched input seal: {path}")


def check_inputs(out, stage, fingerprint=None):
    for required in DEPENDS[stage]:
        root = out / required
        verify_seal(root, "NATIVE-SHA256SUMS" if required == "native" else "SHA256SUMS")
        if fingerprint is not None:
            record = read_json(root / "stage.json")
            require(record == {"stage": required, "batch": fingerprint, "status": "pass"},
                    f"stage {required} was not successful for this batch")


def replay_records(out):
    verify_seal(out)
    rows = []
    keys_required = {"donor", "replay", "tree", "parent", "changed_lines_sha256"}
    for line in (out / "replay-map.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line, object_pairs_hook=unique_pairs)
        keys(row, keys_required, keys_required, where="replay record")
        require(all(OID.fullmatch(row[k]) for k in keys_required - {"changed_lines_sha256"})
                and HASH.fullmatch(row["changed_lines_sha256"]), "malformed replay record")
        require(not rows or row["parent"] == rows[-1]["replay"], "discontinuous replay map")
        rows.append(row)
    require(rows, "sealed replay map has no members")
    return rows


def validator_env(release, environ, *, lookup=None):
    run_env = dict(environ)
    validator, version = release._pin_validator(run_env if lookup is None else lookup, child_env=run_env)
    require(bool(validator and version), "no Claude Code validator resolves for the generator fixture")
    run_env["CLAUDE_BIN"] = validator
    return run_env


class Monitor:
    def __init__(self, sample):
        self.sample = sample
        self.red_seen = False

    def __enter__(self):
        self.sample("start")
        return self

    def red(self):
        if not self.red_seen:
            self.red_seen = True
            self.sample("first-red")

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None:
                self.red()
        finally:
            self.sample("end")


class Space:
    def __init__(self, root, measure=None, *, reserve=30_408_704, floor=20_971_520):
        self.root = root
        self.measure = measure or (lambda path: shutil.disk_usage(path).free // 1024)
        self.reserve, self.floor = reserve, floor
        self.samples = []

    def _check(self, marker, limit, stop):
        value = self.measure(self.root)
        self.samples.append({"utc": now(), "selector": marker, "available_kib": value})
        if value < limit:
            stop()
            raise Refusal(f"{marker} available {value} KiB below {limit} KiB")

    def open(self):
        self._check("start", self.reserve, lambda: None)

    def active(self, stop, marker="running"):
        self._check(marker, self.floor, stop)


def terminate(proc, *, grace=20):
    if proc.poll() is not None:
        return
    for sig, timeout in ((signal.SIGTERM, grace), (signal.SIGKILL, None)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=timeout)
            break
        except subprocess.TimeoutExpired:
            continue


class Runner:
    def __init__(self, cwd, environ, space=None, monitor=None, stopped=None):
        self.cwd = cwd
        self.environ = dict(environ)
        self.space = space
        self.monitor = monitor
        self.stopped = stopped or (lambda: False)

    def run(self, argv, directory, *, env=None, check=True, cwd=None, cleanup=None, stdin=None, observe=None,
            terminate_grace=20):
        if not isinstance(argv, (list, tuple)) or not argv:
            raise TypeError("steps require nonempty argument lists")
        argv = [os.fspath(arg) for arg in argv]
        child_env = {**self.environ, **(env or {})}
        cwd = cwd or self.cwd
        require(not self.stopped(), "batch interrupted before child start")
        directory.mkdir()
        write_json(directory / "argv.json", {"argv": argv, "cwd": str(cwd)})
        write_json(directory / "start.json", now())
        code = 127
        try:
            with (directory / "stdout").open("wb") as out, (directory / "stderr").open("wb") as err:
                if self.space:
                    self.space.active(lambda: None, directory.name)
                try:
                    with subprocess.Popen(argv, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                                          stdout=out, stderr=err,
                                          cwd=cwd, env=child_env, start_new_session=True) as proc:
                        try:
                            while True:
                                try:
                                    code = proc.wait(timeout=5)
                                    break
                                except subprocess.TimeoutExpired:
                                    require(not self.stopped(), "batch interrupted")
                                    if observe:
                                        observe()
                                    if self.space:
                                        self.space.active(lambda: terminate(proc, grace=terminate_grace),
                                                          directory.name)
                            require(not self.stopped(), "batch interrupted")
                            if observe:
                                observe()
                        except BaseException:
                            terminate(proc, grace=terminate_grace)
                            code = proc.returncode
                            if cleanup:
                                cleanup()
                            raise
                except OSError as exc:
                    err.write((str(exc) + "\n").encode())
        finally:
            write_json(directory / "end.json", now())
            (directory / "exit").write_text(f"{code}\n", encoding="utf-8")
        result = subprocess.CompletedProcess(argv, code, (directory / "stdout").read_bytes(),
                                             (directory / "stderr").read_bytes())
        if code and self.monitor:
            self.monitor.red()
        if check:
            require(code == 0, f"{directory.name} exited {code}")
        return result


def module_argv(selector):
    require(MODULE.fullmatch(selector), f"invalid test selector {selector!r}")
    args = ["python3", "-B", "-m", "unittest"]
    if selector.startswith("tools.kit_tests."):
        return args + ["discover", "-s", "tools/kit_tests", "-p", selector.rsplit(".", 1)[-1] + ".py"]
    return args + [selector]


def entry_argv(docker, repo, image, tail, platform, *, common=None, name=None):
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", image), "entry requires an immutable image ID")
    flags = [docker, "run", "--rm", "--init", "--pull=never", "--network", "none",
             "--user", "501:20", "--platform", platform, "--tmpfs", "/scratch:rw,exec,mode=1777"]
    if name:
        flags += ["--name", name]
    if tail[:1] == ["bash"]:
        flags += ["--tmpfs", "/tmp:rw,exec,mode=1777"]
    sources = [repo]
    if common and common != repo and not common.is_relative_to(repo):
        sources.append(common)
    for path in sources:
        flags += ["--mount", f"type=bind,src={path},dst={path},readonly"]
    for key, value in {"HOME": "/scratch", "TMPDIR": "/scratch", "RELAY_ENGINE_ACL_DIR": "/var/tmp",
                       "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": "tools",
                       "PYTHONWARNINGS": "error::ResourceWarning", "RELAY_ENGINE_RESULTS_ROOT": "/scratch",
                       "RELAY_ENGINE_MATRIX_RUN": str(uuid.uuid4())}.items():
        flags += ["-e", f"{key}={value}"]
    return flags + ["-w", str(repo), image, *tail]


def mac_checks(home, scratch, env):
    home, scratch = home.resolve(), scratch.resolve()
    require(not scratch.is_relative_to(home), "macOS checks require temporary storage outside HOME")
    return [sys.executable, "-B", "-m", "unittest", "discover", "-s", "tools/release_check_tests"], {
        **env, "HOME": str(home), "TMPDIR": str(scratch), "PATH": MAC_PATH}


def git_versions(runner, receipts, docker, image, platform):
    commands = [("mac", ["git", "--version"]),
                ("linux", entry_argv(docker, runner.cwd, image, ["git", "--version"], platform))]
    versions = {}
    for leg, argv in commands:
        row = runner.run(argv, receipts / f"git-version-{leg}", env={"PATH": MAC_PATH})
        version = row.stdout.decode().strip()
        require(version.startswith("git version "), f"{leg} Git version unavailable")
        versions[leg] = version
    return versions


def rows_by_selector(summary):
    rows = {}
    for row in summary["rows"]:
        key = f"{row['group']}/{row['name']}"
        require(key not in rows, f"duplicate native selector: {key}")
        rows[key] = row
    return rows


def compare_native(base, tip, removed, added=frozenset()):
    from collections import Counter

    a, b = rows_by_selector(base), rows_by_selector(tip)
    gone = a.keys() - b.keys()
    complete = all(s.get("status") == "complete" for s in (base, tip))
    require(not complete or gone == removed, f"native removed roster differs: {sorted(gone ^ removed)}")
    extra = b.keys() - a.keys()
    require(not complete or extra == added, f"native tip-only roster differs: {sorted(extra ^ added)}")

    def small(row):
        if row is None:
            return {"state": "missing"}
        return {k: row[k] for k in ("exit", "tests", "skipped", "failures", "errors", "wall_seconds",
                                    "green", "summaries", "first_failure_lines")}

    def summary(s):
        groups = {}
        for row in s["rows"]:
            groups.setdefault(row["group"], Counter()).update(
                steps=1, green=int(row["green"]), tests=row["tests"], failures=row["failures"],
                errors=row["errors"], skips=row["skipped"])
        return {k: s.get(k) for k in ("status", "blocker", "commit", "tree", "run", "wall_seconds",
                 "minimum_available_kib", "stopped_available_kib", "repo_after", "verified")} | {
                    "groups": {k: dict(v) for k, v in groups.items()}}

    def comparison(key):
        return {"selector": key, "base": small(a[key]), "tip": small(b.get(key))}

    red = [comparison(k) for k, row in sorted(a.items())
           if row["green"] and k not in removed and (complete or k in b) and not b.get(k, {}).get("green")]
    tip_only = [{"selector": k, "tip": small(b[k])} for k in sorted(b.keys() - a.keys())]
    status = "new-red" if red or any(not b[k]["green"] for k in extra) else "pass" if complete else "stop"
    return {"status": status, "removed": sorted(gone) if complete else [],
            "base_findings": [comparison(k) for k, row in sorted(a.items()) if not row["green"]],
            "new_red": red, "tip_only": tip_only, "phases": {"base": summary(base), "tip": summary(tip)}}


def native_leg(transport, expected, baseline_dir, baseline, tip, tree, bundle, removed, added=frozenset()):
    values = transport.preflight()
    for name, value in expected.items():
        require(values.get(name) == value, f"native {name}: expected {value}, observed {values.get(name)}")
    require(values.get("available_kib", 0) >= 100 * 1024**2, "native start requires 100 GiB")
    verify_seal(baseline_dir)
    result = transport.run_bundle(bundle, tip, tree, 50 * 1024**2)
    require((result["commit"], result["tree"]) == (tip, tree), "native execution has different commit/tree")
    return compare_native(baseline, result, removed, added)


def result_summary(result):
    # unittest writes its report to stderr. stdout belongs to the tests and may
    # contain arbitrary "OK" lines even when the runner reports a skip.
    lines = result.stderr.splitlines()
    for i in range(len(lines) - 1, 0, -1):
        match = re.fullmatch(rb"Ran (\d+) tests? in \S+s", lines[i])
        if match and lines[i - 1] == b"-" * 70:
            count = int(match[1])
            status = [line for line in lines[i + 1:] if line.strip()]
            return count, result.returncode == 0 and count > 0 and status == [b"OK"]
    return None, False


def squash_diff(raw):
    # Header addresses and hunk coordinates may change on replay; filenames,
    # mode changes, binary patches, and the ordered changed lines may not.
    keep, hunk, binary = [], False, False
    for line in raw.split(b"\n"):
        if line.startswith(b"diff --git "):
            hunk, binary = False, False
            keep.append(line)
        elif line.startswith(b"@@ "):
            hunk = True
        elif line == b"GIT binary patch":
            binary = True
            keep.append(line)
        elif binary or (hunk and line.startswith((b"+", b"-", b"\\"))) or (
                not hunk and line.startswith((b"new file mode ", b"deleted file mode ",
                                             b"old mode ", b"new mode ", b"Binary files "))):
            keep.append(line)
    return b"\n".join(keep)


def clean_status(result):
    require(not result.stdout, "batch worktree is not clean")


class Batch:
    def __init__(self, release, repo, output, config, environ):
        self.release, self.repo, self.output = release, repo.resolve(), output.resolve()
        self.config = parse(config)
        self.diff = self.config["differences"]
        self.caller_env = dict(environ)
        self.environ = {**self.caller_env, "PATH": MAC_PATH, "PYTHONPATH": "tools",
                        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONWARNINGS": "error::ResourceWarning",
                        "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"}
        self.fingerprint = hashlib.sha256(json.dumps(self.config, separators=(",", ":")).encode()).hexdigest()

    def run(self, stage):
        require(stage in DEPENDS, f"unknown batch stage {stage}")
        require(not self.output.is_relative_to(self.repo), "batch evidence must be outside the worktree")
        check_inputs(self.output, stage, self.fingerprint)
        if stage == "report":
            verify_seal(self.output / "run")
            run = read_json(self.output / "run" / "summary.json")
            require(run["status"] == "pass" and run["tip"] == self.tip()[0],
                    "run summary is not a pass at the sealed tip")
        self.output.mkdir(parents=True, exist_ok=True)
        dest = self.output / stage
        dest.mkdir()
        self.dest = dest
        self.space = Space(dest)
        _env = self.environ

        def memory(marker):
            raw = Runner(self.repo, _env)
            for label, argv in (("swap", ["/usr/sbin/sysctl", "-n", "vm.swapusage"]),
                                ("memory-pressure", ["/usr/bin/memory_pressure"])):
                result = raw.run(argv, dest / f"{label}-{marker}", check=False)
                if label == "memory-pressure":
                    match = re.search(rb"^System-wide memory free percentage: (\d+)%", result.stdout, re.M)
                    require(result.returncode == 0 and match, "memory free percentage unavailable")
                    (dest / f"memory-free-{marker}.txt").write_bytes(match[0] + b"\n")
                else:
                    require(result.returncode == 0 and b"used =" in result.stdout, "swap in use unavailable")

        monitor = Monitor(memory if sys.platform == "darwin" else lambda _: None)
        self.runner = Runner(self.repo, _env, self.space, monitor,
                             getattr(self.release, "stopped", None))
        status = "stop"
        try:
            with monitor:
                self.space.open()
                method = {"host-image-admission": self.admission, "mac-checks": self.mac,
                          "full-ordinary": self.full}.get(stage) or getattr(self, stage)
                method()
                status = "pass"
        finally:
            with (dest / "space.jsonl").open("w", encoding="utf-8") as stream:
                for sample in self.space.samples:
                    stream.write(json.dumps(sample) + "\n")
            write_json(dest / "stage.json", {"stage": stage, "batch": self.fingerprint, "status": status})
            seal(dest, "NATIVE-SHA256SUMS" if stage == "native" else "SHA256SUMS")

    def git(self, label, *args, **kwargs):
        store = kwargs.pop("store", self.dest)
        return self.runner.run(["git", *args], store / label, **kwargs)

    def head(self, label="oids"):
        return self.git(label, "rev-parse", "HEAD", "HEAD^{tree}").stdout.decode().splitlines()

    def status(self, label="status", **kwargs):
        clean_status(self.git(label, "--no-optional-locks", "status", "--porcelain",
                              "--untracked-files=all", "--ignored", **kwargs))

    def tip(self):
        rows = replay_records(self.output / "assembly")
        require([(r["donor"], r["tree"]) for r in rows] ==
                [(r["donor"], r["tree"]) for r in self.config["members"]], "sealed replay map disagrees with plan")
        require(rows[0]["parent"] == self.config["base"], "sealed replay has wrong base")
        return rows[-1]["replay"], rows[-1]["tree"]

    def assembly(self):
        base = self.config["base"]
        self.status()
        require(self.head()[0] == base, "assembly must start at the pinned base in an isolated worktree")
        branch = self.git("branch", "symbolic-ref", "--short", "HEAD").stdout.decode().strip()
        require(branch not in {"main", "master", "v3"}, "assembly requires a dedicated batch branch")
        local_git = self.git("git-dir", "rev-parse", "--absolute-git-dir").stdout
        common_git = self.git("common-git-dir", "rev-parse", "--path-format=absolute",
                              "--git-common-dir").stdout
        require(local_git != common_git, "assembly requires a linked worktree")
        rows = []
        parent = base
        for member in self.config["members"]:
            donor, expected = member["donor"], member["tree"]
            d = self.dest / donor[:8]
            d.mkdir()
            ancestry = self.git("donor-parents", "rev-list", "--parents", "-n", "1", donor,
                                store=d).stdout.decode().split()
            require(len(ancestry) == 2, f"donor is not a one-parent commit: {donor}")
            picked = self.git("pick", "-c", "core.hooksPath=/dev/null", "cherry-pick", "--no-gpg-sign",
                              "--no-edit", donor, store=d, check=False)
            if picked.returncode:
                conflicts = self.git("conflicts", "diff", "--name-only", "--diff-filter=U", "-z",
                                     store=d).stdout.split(b"\0")[:-1]
                require(conflicts and all(path == b"plugins/PROVENANCE.json" for path in conflicts),
                        f"donor conflict outside generated provenance: {donor}")
                self.runner.run([sys.executable, "-B", "tools/generate-plugins.py"], d / "regenerate")
                self.git("add", "add", "--", "plugins", store=d)
                self.git("continue", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgSign=false",
                         "cherry-pick", "--continue", store=d, env={"GIT_EDITOR": "/usr/bin/true"})
            tip, tree = self.git("oids", "rev-parse", "HEAD", "HEAD^{tree}", store=d).stdout.decode().splitlines()
            require(tree == expected, f"replay tree differs for {donor}")
            actual = self.git("parents", "rev-list", "--parents", "-n", "1", tip, store=d).stdout.decode().split()
            require(actual == [tip, parent], f"unexpected parents for replay {tip}")
            diffs = []
            for label, before, after in (("donor-diff", ancestry[1], donor), ("replay-diff", parent, tip)):
                raw = self.git(label, "diff", "--binary", "--no-ext-diff", "--no-renames", "--no-color",
                               before, after, "--", ".", ":(exclude)plugins/**", store=d).stdout
                diffs.append(squash_diff(raw))
            require(diffs[0] == diffs[1], f"non-generated changed lines differ for {donor}")
            for label, name in (("api-check", "generate-api.py"), ("plugin-check", "generate-plugins.py")):
                if (self.repo / "tools" / name).is_file():
                    self.runner.run([sys.executable, "-B", f"tools/{name}", "--check"], d / label)
                    self.replay_exits(d, label)
            registry = self.repo / "tools/relay_engine/tests/test_api_registry.py"
            if registry.is_file():
                self.runner.run([sys.executable, "-B", "-m", "unittest",
                                 "relay_engine.tests.test_api_registry.TestErrorCatalog.test_legacy_registry_unchanged"],
                                d / "legacy-pin")
                self.replay_exits(d, "legacy-pin")
            self.status("status-after", store=d)
            rows.append({"donor": donor, "replay": tip, "tree": tree, "parent": parent,
                         "changed_lines_sha256": hashlib.sha256(diffs[0]).hexdigest()})
            parent = tip
            (self.dest / "replay-map.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows),
                                                       encoding="utf-8")
        write_json(self.dest / "tip.json", {"base": base, "tip": tip, "tree": tree})

    @staticmethod
    def replay_exits(directory, label):
        for name in ("exit", "stdout", "stderr"):
            shutil.copyfile(directory / label / name, directory / f"{label}.{name}")

    def expect_tip(self):
        tip, tree = self.tip()
        require(self.head() == [tip, tree], "worktree commit/tree differ from sealed replay")
        self.status()
        return tip, tree

    def admission(self):
        tip, tree = self.expect_tip()
        env = validator_env(self.release, self.environ, lookup=self.caller_env)
        path = env["CLAUDE_BIN"]
        version = self.runner.run([path, "--version"], self.dest / "validator", env=env).stdout.decode().strip()
        docker = self.release._docker_binary(self.environ)
        image = self.config["image"]
        recipe = self.repo / "tools/release-check.Dockerfile"
        if recipe.is_file():
            changed = self.git("recipe-delta", "diff", self.config["base"], tip, "--",
                               "tools/release-check.Dockerfile").stdout
            require(not changed, "pinned image recipe changed; batch driver does not build images")
        fmt = "{{.Id}} {{.Os}}/{{.Architecture}}"
        observed = self.runner.run([docker, "image", "inspect", "--format", fmt, image],
                                   self.dest / "image-inspect").stdout.decode().split()
        require(len(observed) == 2 and observed[0] == image and observed[1] in ("linux/arm64", "linux/amd64"),
                "installed image identity differs")
        write_json(self.dest / "summary.json", {"status": "admitted", "tip": tip, "tree": tree,
                   "outer_id": image, "validator_path": path, "validator": version,
                   "platform": observed[1], "docker": docker, "platform_effective_id": image,
                   "descriptor": {}, "recipe_sha256": digest(recipe) if recipe.is_file() else None,
                   "driver": f"Python {sys.version.split()[0]}",
                   "available_kib": min(s["available_kib"] for s in self.space.samples)
                   if self.space.samples else None})

    def admitted(self, tip, tree):
        row = read_json(self.output / "host-image-admission" / "summary.json")
        require((row["status"], row["tip"], row["tree"], row["outer_id"]) ==
                ("admitted", tip, tree, self.config["image"]), "admission does not match the sealed tip")
        return row

    def entry(self):
        tip, tree = self.expect_tip()
        info = self.admitted(tip, tree)
        image, docker, platform = info["outer_id"], info["docker"], info["platform"]
        common = Path(self.git("common-git-dir", "rev-parse", "--path-format=absolute",
                               "--git-common-dir").stdout.decode().strip())
        items = self.config["entry_modules"]
        write_json(self.dest / "member-map.json", items)
        mac = read_json(self.output / "mac-checks" / "summary.json")
        summary = {key: mac[key] for key in ("mac_generator_fixture", "mac_release_check", "git_versions")}
        summary.update(status="stop", tree=tree, tip=tip, image=image, items=[])
        for label in ("mac-generator-fixture", "mac-release-check", "git-version-mac", "git-version-linux"):
            folder = self.output / "mac-checks" / label
            if folder.is_dir():
                shutil.copytree(folder, self.dest / label)

        def container(label, tail):
            name = f"adt-batch-{uuid.uuid4().hex}"
            command = entry_argv(docker, self.repo, image, tail, platform, common=common, name=name)
            return self.runner.run(command, self.dest / label, check=False,
                                   cleanup=lambda: Runner(self.repo, self.environ).run([docker, "rm", "-f", name],
                                                       self.dest / (label + "-stop"), check=False))

        try:
            self.space.active(lambda: None, "entry-before")
            for i, (selector, member_names) in enumerate(items.items(), 1):
                relative = Path(selector.replace(".", "/") + ".py")
                module = self.repo / (relative if selector.startswith("tools.") else Path("tools") / relative)
                require(module.is_file(), f"missing entry module {selector}")
                label = f"{i:02d}-{selector.rsplit('.', 1)[-1]}"
                result = container(label, module_argv(selector))
                count, green = result_summary(result)
                summary["items"].append({"selector": selector, "members": member_names, "count": count,
                                         "exit": result.returncode, "verdict": "pass" if green else "stop",
                                         "records": label})
                require(green, f"entry mismatch at {selector}")
            if self.diff["adapter_shell"]:
                result = container("adapter-shell", ["bash", "tools/adapters/claude-code/test-adapter.sh"])
                body = result.stdout + result.stderr
                counts = list(map(int, re.findall(rb"^Ran (\d+) tests? in ", body, re.M)))
                green = result.returncode == 0 and b"PASS relay-monitor unittest" in body
                summary["adapter_shell"] = {"exit": result.returncode, "unittest_counts": counts,
                                            "result": "pass" if green else "stop"}
                require(green, "Adapter shell entry did not pass")
            self.status("status-after")
            self.space.active(lambda: None, "entry-after")
            if self.space.samples:
                samples = {s["selector"]: s["available_kib"] for s in self.space.samples}
                summary.update(before_kib=samples["entry-before"], after_kib=samples["entry-after"],
                               minimum_available_kib=min(samples.values()))
                for i, row in enumerate(summary["items"], 1):
                    summary[f"space-{i:02d}_kib"] = samples[row["records"]]
            summary.update(status="pass", modules=len(items), tests=sum(row["count"] for row in summary["items"]))
        except BaseException as exc:
            summary["blocker"] = str(exc)
            raise
        finally:
            write_json(self.dest / "summary.json", summary)

    def mac(self):
        tip, tree = self.expect_tip()
        info = self.admitted(tip, tree)
        require(sys.platform == "darwin", "macOS checks require macOS")
        base = {**self.environ, "CLAUDE_BIN": info["validator_path"], "ADT_RELEASE_CHECK_IMAGE": info["outer_id"]}
        env = validator_env(self.release, base)
        require(env["CLAUDE_BIN"] == info["validator_path"], "the admitted validator moved")
        summary = {"status": "stop", "tip": tip, "tree": tree}
        repo_files = self.git("changed-paths", "diff", "--name-only", self.config["base"], tip).stdout.splitlines()
        try:
            with tempfile.TemporaryDirectory(prefix="adt-batch-mac-", dir="/tmp") as scratch:
                argv, env = mac_checks(Path.home(), Path(scratch), env)
                changes_generator = any(p in repo_files for p in (b"tools/generate-plugins.py",
                                                                   b"tools/check-generate-plugins.py"))
                if changes_generator or self.diff["mac_generator_fixture"]:
                    fixture = self.runner.run([sys.executable, "-B", "tools/check-generate-plugins.py"],
                                              self.dest / "mac-generator-fixture", env=env, check=False)
                    summary["mac_generator_fixture"] = {"result": "pass" if not fixture.returncode else "stop",
                                                        "exit": fixture.returncode}
                    require(fixture.returncode == 0, "macOS generator fixture failed")
                else:
                    summary["mac_generator_fixture"] = {"result": "not-scheduled",
                                                        "reason": "no generator script changed"}
                result = self.runner.run(argv, self.dest / "mac-release-check", env=env, check=False)
                count, green = result_summary(result)
                summary["mac_release_check"] = {"exit": result.returncode, "tests": count,
                                               "result": "pass" if green else "stop", "tmpdir": scratch}
                require(green, "macOS release-check discovery did not pass")
            summary["git_versions"] = git_versions(self.runner, self.dest, info["docker"], info["outer_id"],
                                                   info["platform"])
            self.status("status-after")
            summary["status"] = "pass"
        finally:
            write_json(self.dest / "summary.json", summary)

    def base_full_roster(self, records):
        tree = self.git("base-tracked-paths", "ls-tree", "-rz", "--name-only", self.config["base"],
                        "--", "tools", store=records).stdout
        with tempfile.TemporaryDirectory(prefix="adt-batch-base-roster-") as folder:
            snapshot = Path(folder)
            for item in tree.split(b"\0"):
                if not item:
                    continue
                path = Path(os.fsdecode(item))
                require(not path.is_absolute() and ".." not in path.parts, "invalid base tree path")
                target = snapshot / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()
            adapter = snapshot / "tools/adapters/claude-code/test-adapter.sh"
            if adapter.is_file():
                result = self.git("base-adapter-script", "show",
                                  f"{self.config['base']}:tools/adapters/claude-code/test-adapter.sh",
                                  store=records)
                adapter.write_bytes(result.stdout)
            steps = self.release.steps(snapshot)
            return {leg: [row.id for row in self.release.selected_steps(steps, leg, self.release.exclusions)]
                    for leg in ("mac", "linux")}

    def full(self):
        tip, tree = self.expect_tip()
        info = self.admitted(tip, tree)
        require(sys.platform == "darwin", "combined ordinary batch legs run on the Mac host")
        env = validator_env(self.release, {**self.environ, "CLAUDE_BIN": info["validator_path"],
                         "DOCKER": info["docker"]})
        require(env["CLAUDE_BIN"] == info["validator_path"], "the admitted validator moved")
        records = self.output / "run"
        records.mkdir()
        steps = self.release.steps(self.repo)
        expected = {leg: [row.id for row in self.release.selected_steps(steps, leg, self.release.exclusions)]
                    for leg in ("mac", "linux")}
        uncovered = self.release.uncovered(self.repo, steps, self.release.exclusions)
        write_json(records / "uncovered.json", uncovered)
        write_json(records / "expected-steps.json", expected)
        head_names = {name for ids in expected.values() for name in ids}
        base_names = self.base_full_roster(records)
        declared_files = {f"relay_engine.tests.{name.split('/', 1)[1]}"
                          for name in self.diff["removed_steps"]
                          if name.startswith(("engine/", "cross-root/"))}
        baseline_names = {name for ids in base_names.values() for name in ids}
        removed = baseline_names - head_names
        added = head_names - baseline_names
        require(removed == (declared_files & baseline_names), "full roster removed an undeclared selection")
        require(added == set(self.diff["full_added_steps"]), "full roster added an undeclared selection")
        for leg, before in base_names.items():
            require([name for name in expected[leg] if name not in added] ==
                    [name for name in before if name not in removed], f"{leg} full roster order or scope drift")
        write_json(records / "removed-steps.json", sorted(removed))
        verified = []
        for row in replay_records(self.output / "assembly"):
            directory = self.output / "assembly" / row["donor"][:8]
            exits = {}
            for check in ("api-check", "plugin-check", "legacy-pin"):
                path = directory / f"{check}.exit"
                require(path.is_file() and path.read_bytes() == b"0\n", f"missing or failed {check}: {row['replay']}")
                exits[check] = 0
            parent_and_tree = self.git("check-replay-" + row["donor"][:8], "rev-parse",
                                       row["replay"] + "^", row["replay"] + "^{tree}",
                                       store=records).stdout.decode().splitlines()
            require(parent_and_tree == [row["parent"], row["tree"]], "sealed replay Git identities differ")
            verified.append({**row, "exits": exits})
        entry = read_json(self.output / "entry" / "summary.json")
        require((entry["status"], entry["tip"], entry["tree"], entry["image"]) ==
                ("pass", tip, tree, info["outer_id"]), "entry summary pins differ")
        receipt = {"status": "stop", "tip": tip, "tree": tree, "image": info["outer_id"],
                   "inputs": {key: digest(self.output / key / "SHA256SUMS")
                              for key in ("assembly", "host-image-admission", "entry")},
                   "verified_replays": verified, "entry_count": entry["tests"], "legs": {}}
        offsets = {}

        def observed_red():
            for leg in ("mac", "linux"):
                directory = self.dest / leg
                result = directory / "results.json"
                if result.is_file() and not self.runner.monitor.red_seen:
                    try:
                        row = read_json(result)
                    except (OSError, ValueError):
                        row = {}
                    if any(step["outcome"] != "pass" for step in row.get("steps", [])):
                        self.runner.monitor.red()
                for path in sorted((directory / "logs").glob("*.log")):
                    with path.open("rb") as stream:
                        stream.seek(offsets.get(path, 0))
                        data = stream.read()
                        end = data.rfind(b"\n") + 1
                        offsets[path] = stream.tell() - (len(data) - end)
                    if re.search(rb"^FAILED \((?:failures|errors|skipped|unexpected successes)=", data[:end], re.M):
                        self.runner.monitor.red()

        def power(label):
            result = self.runner.run(["/usr/bin/pmset", "-g", "log"], records / label)
            return [line for line in result.stdout.decode(errors="replace").splitlines()
                    if re.match(r"^\d{4}-\d{2}-\d{2}", line)
                    and (" Sleep " in line or " Wake " in line or "DarkWake" in line)]

        try:
            require(not uncovered, "ordinary run has uncovered test units")
            before = power("power-before")
            self.space.active(lambda: None, "full-before")
            receipt["start_available_kib"] = self.space.samples[-1]["available_kib"]
            # The output already exists for batch receipts but contains none of
            # release-check's own output files or leg directories.
            scratch = tempfile.mkdtemp(prefix="adt-batch-full-", dir="/tmp")
            try:
                receipt["scratch"] = scratch
                argv = [sys.executable, "-B", "tools/release-check.py", "full", "--out", self.dest,
                        "--leg", "both", "--image", info["outer_id"], "--workers", str(self.diff["workers"]),
                        "--cap-seconds", str(self.diff["cap_seconds"])]
                write_json(records / "argv.json", [str(arg) for arg in argv])
                receipt["started_at"] = now()
                run = self.runner.run(argv, records / "runner", env={**env, "TMPDIR": scratch},
                                      check=False, observe=observed_red, terminate_grace=FULL_TERMINATE_GRACE)
                receipt.update(ended_at=now(), exit=run.returncode)
                result = read_json(self.dest / "release-check.json")
                receipt["release_summary"] = result
                require(set(result["legs"]) == {"mac", "linux"}, "full receipts missing a leg")
                for leg in ("mac", "linux"):
                    row = read_json(self.dest / leg / "results.json")
                    reds = [{k: step[k] for k in ("id", "outcome", "reason")} for step in row["steps"]
                            if step["outcome"] != "pass" or step["exit_code"] or step["leaked"]]
                    receipt["legs"][leg] = {"exit": row["exit"], "steps": len(row["steps"]), "red": reds,
                                            "unattributed": row["unattributed"], "exclusions": row["exclusions"]}
                    require(row["commit"] == tip and not row["interrupted"], f"{leg} commit or interruption differs")
                    require([step["id"] for step in row["steps"]] == expected[leg], f"{leg} roster drift")
                    require(all((self.dest / leg / "logs" / Path(step["log"]).name).is_file()
                                for step in row["steps"] if step["log"]), f"{leg} missing step log")
                    if leg == "linux":
                        require(row["image"] == info["outer_id"], "Linux full image differs")
                require(run.returncode == result["exit"] == 0 and result["commit"] == tip
                        and result["release"] is False and not result["interrupted"]
                        and all(row["exit"] == 0 and not row["red"] and not row["unattributed"]
                                for row in receipt["legs"].values()), "ordinary full run did not pass")
                residue = sorted(path.name for path in Path(scratch).iterdir())
                write_json(records / "scratch-residue.json", residue)
                require(not residue, "full run left scratch residue")
            finally:
                if not any(Path(scratch).iterdir()):
                    Path(scratch).rmdir()
            after = power("power-after")
            previous = set(before)
            delta = [line for line in after if line not in previous]
            write_json(records / "power-delta.json", delta)
            require(not delta, "sleep or wake during ordinary full")
            self.status("status-after")
            self.space.active(lambda: None, "full-after")
            receipt["end_available_kib"] = self.space.samples[-1]["available_kib"]
            receipt["status"] = "pass"
        except BaseException as exc:
            receipt["blocker"] = str(exc)
            raise
        finally:
            receipt["minimum_available_kib"] = min(s["available_kib"] for s in self.space.samples)
            write_json(records / "summary.json", receipt)
            seal(records)

    def native(self):
        tip, tree = self.expect_tip()
        baseline_path = Path(self.config["native_base"])
        verify_seal(baseline_path)
        baseline = read_json(baseline_path / "records" / "summary.json")
        require(baseline["status"] == "complete", "native baseline stopped")
        baseline["verified"] = {"manifest_sha": digest(baseline_path / "SHA256SUMS"),
                                "files": len(manifest(baseline_path, "SHA256SUMS")),
                                **{k: baseline[k] for k in ("status", "commit", "tree")}}
        write_json(self.dest / "baseline-local-verified.json", baseline["verified"])
        ref = self.git("native-ref", "symbolic-ref", "HEAD").stdout.decode().strip()
        require(self.git("native-ref-pin", "rev-parse", ref).stdout.decode().strip() == tip,
                "native bundle branch moved")
        bundle = self.dest / "tip.bundle"
        self.git("bundle-create", "bundle", "create", bundle, ref)
        bundle_head = self.git("bundle-verify", "bundle", "list-heads", bundle).stdout.decode().splitlines()
        require(bundle_head == [f"{tip} {ref}"], "bundle doesn't name the exact tip")
        old_selectors = set(rows_by_selector(baseline))
        new_selectors = set(native_roster(self.repo, self.config["kit_modules"]))
        removed = old_selectors - new_selectors
        added = new_selectors - old_selectors
        require(removed == set(self.diff["removed_steps"]) and added == set(self.diff["native_added_steps"]),
                "native roster differs beyond named differences")
        transport = NativeTransport(self.runner, self.dest, self.config["native"],
                                    self.config["kit_modules"], baseline)
        comparison = native_leg(transport, self.config["native"]["expected"], baseline_path, baseline,
                                tip, tree, bundle, removed, added)
        write_json(self.dest / "comparison.json", comparison)
        require(comparison["status"] == "pass", f"native comparison: {comparison['status']}")

    def report(self):
        tip, tree = self.tip()
        stages = {key: digest(self.output / key / ("NATIVE-SHA256SUMS" if key == "native" else "SHA256SUMS"))
                  for key in (*DEPENDS["report"], "run")}
        write_json(self.dest / "summary.json", {"status": "pass", "tip": tip, "tree": tree,
                   "assembly": {"base": self.config["base"], "tip": tip, "tree": tree},
                   "entry": read_json(self.output / "entry" / "summary.json"),
                   "mac": read_json(self.output / "mac-checks" / "summary.json"),
                   "full": read_json(self.output / "run" / "summary.json"),
                   "native": read_json(self.output / "native" / "comparison.json"),
                   "seals": stages})


def native_roster(repo, kit):
    tests = sorted((repo / "tools/relay_engine/tests").glob("test_*.py"))
    roster = {"generator/plugins": ["python3", "-B", "tools/generate-plugins.py", "--check"],
              "generator/api": ["python3", "-B", "tools/generate-api.py", "--check"]}
    for path in tests:
        name = path.stem
        group = "cross-root" if name.startswith(("test_xroot", "test_b9_fold", "test_authority_b9")) else "engine"
        roster[f"{group}/{name}"] = module_argv("relay_engine.tests." + name)
    for name in kit:
        require((repo / "tools/kit_tests" / (name + ".py")).is_file(), f"missing native Kit test {name}")
        roster[f"kit/{name}"] = module_argv("tools.kit_tests." + name)
    roster["adapter/test-adapter"] = ["bash", "tools/adapters/claude-code/test-adapter.sh"]
    return roster


class NativeTransport:
    """Send only a fixed Python entry point to the remote login shell.

    Config and bundle contents travel on standard input. Native test commands are
    formed and executed by Python, as lists, on the identified host.
    """
    def __init__(self, runner, dest, config, kit, baseline):
        self.runner, self.dest, self.config = runner, dest, config
        self.kit, self.baseline = kit, baseline
        self.argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
                     "-o", "ServerAliveInterval=20", "-o", "ServerAliveCountMax=4",
                     config["host"], "/usr/bin/python3", "-B", "-"]

    def call(self, label, script, bundle=None, **kwargs):
        # SSH exec uses the fixed Python command above. No file-supplied argv,
        # path, refspec or user value is embedded in a remote shell command.
        import base64
        with tempfile.TemporaryFile() as stdin:
            stdin.write(Path(__file__).read_bytes())
            stdin.write(b"\n")
            if bundle is not None:
                stdin.write(b'BUNDLE_DATA = (\n')
                with bundle.open("rb") as source:
                    for data in iter(lambda: source.read(48 * 1024), b""):
                        stdin.write(b'b"' + base64.b64encode(data) + b'"\n')
                stdin.write(b")\n")
            stdin.write(script.encode("utf-8"))
            stdin.seek(0)
            return self.runner.run(self.argv, self.dest / label, stdin=stdin, **kwargs)

    def preflight(self):
        result = self.call("host-before", "print(json.dumps(native_identity()))\n")
        return json.loads(result.stdout)

    def run_bundle(self, bundle, tip, tree, floor):
        import tarfile
        import io

        red_baseline = {k: {"skipped": r["skipped"], "failures": r["failures"], "errors": r["errors"],
                            "exit": r["exit"], "first_failure_lines": r["first_failure_lines"]}
                        for k, r in rows_by_selector(self.baseline).items() if not r["green"]}
        observed_base = self.baseline["verified"]
        params = (self.config["expected"], self.kit, tip, tree, floor, digest(bundle),
                  red_baseline, self.baseline["run"], observed_base["manifest_sha"])
        result = self.call("tip.ssh", f"native_remote(BUNDLE_DATA, *{params!r})\n", bundle=bundle, check=False)
        dest = self.dest / "retained-tip"
        dest.mkdir()
        require(result.stdout, "native remote produced no receipt archive")
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as archive:
            seen = set()
            for member in archive:
                name = member.name
                path = Path(name)
                require(not path.is_absolute() and ".." not in path.parts and path.as_posix() == name
                        and name not in seen and member.isfile()
                        and (name == "SHA256SUMS" or (path.parts and path.parts[0] in {"records", "results"})),
                        f"invalid native receipt path {name}")
                seen.add(name)
                target = dest / path
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
        verify_seal(dest)
        row = read_json(dest / "records" / "summary.json")
        row["verified"] = {"manifest_sha": digest(dest / "SHA256SUMS"), "files": len(seen) - 1,
                           **{k: row[k] for k in ("status", "commit", "tree")}}
        write_json(self.dest / "tip.verified.json", row["verified"])
        require((result.returncode == 0) == (row["status"] == "complete"),
                "native host exit and sealed disposition disagree")
        return row


def native_identity():
    import platform

    os_release = platform.freedesktop_os_release()
    return {
        "os": f"{platform.system()} {os_release['ID']} {os_release['VERSION_ID']} {platform.machine()}",
        "python": platform.python_version(),
        "git": subprocess.check_output(["/usr/bin/git", "--version"], text=True).strip(),
        "uid": os.getuid(),
        "available_kib": shutil.disk_usage(Path.home() / "remote-work").free // 1024,
    }


def native_remote(encoded, expected, kit, tip, tree, floor, bundle_sha, red_baseline,
                  baseline_run, baseline_manifest):
    import base64
    import tarfile
    import time

    current = native_identity()
    for key, value in expected.items():
        require(current[key] == value, f"remote {key} changed after preflight")
    require(current["available_kib"] >= 100 * 1024**2, "native free space below 100 GiB before receiving bundle")
    top = Path.home().resolve() / "remote-work"
    require(top.is_dir() and not top.is_symlink(), "native root unavailable")
    parent = top / "adt-v3-runs"
    parent.mkdir(exist_ok=True)
    require(not parent.is_symlink(), "native runs path may not be a symlink")
    old = Path(baseline_run)
    require(old.is_absolute() and old.resolve(strict=True) == old and old.is_relative_to(parent),
            "native baseline is not located in the retained runs directory")
    old_seal = next((p for p in (old / "receipts", old)
                     if (p / "SHA256SUMS").is_file() and digest(p / "SHA256SUMS") == baseline_manifest), None)
    require(old_seal is not None, "native baseline manifest differs from local custody")
    if old_seal == old:
        # Historic runs kept the bundle and checkout beside the sealed records/results.
        verify_native_remote_receipts(old_seal)
    else:
        verify_seal(old_seal)
    root = Path(tempfile.mkdtemp(prefix="adt-batch-", dir=parent))
    bundle = root / "code.bundle"
    bundle.write_bytes(base64.b64decode(encoded, validate=True))
    out = root / "receipts"
    records = out / "records"
    for d in (records, out / "results", root / "h", root / "t", root / "acl"):
        d.mkdir(parents=True, mode=0o700)
    import pwd
    user = pwd.getpwuid(os.getuid()).pw_name
    env = {"PATH": "/usr/bin:/bin", "USER": user, "LOGNAME": user, "HOME": str(root / "h"), "TMPDIR": str(root / "t"),
           "PYTHONPATH": "tools", "PYTHONWARNINGS": "error::ResourceWarning",
           "PYTHONDONTWRITEBYTECODE": "1", "RELAY_ENGINE_RESULTS_ROOT": str(out / "results"),
           "RELAY_ENGINE_ACL_DIR": str(root / "acl"), "RELAY_ENGINE_MATRIX_RUN": str(uuid.uuid4()),
           "ADT_TOOLCHAINS": str(Path.home() / ".local/share/adt-toolchains"),
           "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0",
           "GIT_NO_LAZY_FETCH": "1"}
    write_json(records / "env.json", env)
    (records / "driver.pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    space = Space(root, reserve=100 * 1024**2, floor=floor)
    runner = Runner(root, env, space)
    repo = root / "repo"
    pre = records / "preflight"
    pre.mkdir()
    began = time.monotonic()
    summary = {"status": "stopped", "phase": "tip", "run": str(root), "commit": tip, "tree": tree,
               "started": now(), "rows": []}

    def interrupted(signum, _):
        raise InterruptedError(f"native signal {signum}")

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, interrupted)

    def checks(name, *argv, cwd=root):
        return runner.run(list(argv), pre / name, cwd=cwd).stdout.decode().strip()

    try:
        space.open()
        require(digest(bundle) == bundle_sha, "transferred bundle digest differs")
        write_json(records / "bundle.json", {"sha256": bundle_sha, "bytes": bundle.stat().st_size})
        checks("verify-init", "git", "init", "-q", str(root / "verify"))
        checks("bundle-verify", "git", "bundle", "verify", str(bundle), cwd=root / "verify")
        checks("clone", "git", "clone", "--no-checkout", str(bundle), str(repo))
        checks("checkout", "git", "checkout", "--detach", tip, cwd=repo)
        require(checks("oids", "git", "rev-parse", "HEAD", "HEAD^{tree}", cwd=repo).splitlines() ==
                [tip, tree], "native checkout OIDs differ")
        require(not checks("clean", "git", "status", "--short", "--ignored", cwd=repo), "native checkout is dirty")
        checks("acl-set", "setfacl", "-d", "-m", "u::rwx,g::r-x,o::---", str(root / "acl"))
        require("default:user::rwx" in checks("acl-get", "getfacl", "-p", str(root / "acl")), "native ACL unavailable")
        roster = native_roster(repo, kit)
        write_json(records / "roster.json", {
            key: [name.split("/", 1)[1] for name in roster if name.startswith(key + "/")]
            for key in ("engine", "cross-root", "kit")})
        for selector, argv in roster.items():
            group, name = selector.split("/", 1)
            folder = records / group / name
            folder.parent.mkdir(exist_ok=True)
            start, started = time.monotonic(), now()
            result = runner.run(argv, folder, cwd=repo, check=False)
            row = native_receipt(result, group, name, argv, repo, started, time.monotonic() - start)
            write_json(folder / "receipt.json", row)
            summary["rows"].append(row)
            if not row["green"]:
                require(matches_native_baseline(row, red_baseline.get(selector)),
                        f"new native red: {selector}")
        summary["repo_after"] = checks("clean-after", "git", "status", "--short", "--ignored", cwd=repo)
        require(all(line.startswith("!! ") for line in summary["repo_after"].splitlines()),
                "native run left non-ignored residue")
        summary["status"] = "complete"
    except Exception as exc:
        summary["blocker"] = f"{type(exc).__name__}: {exc}"
    finally:
        summary.update(ended=now(), wall_seconds=round(time.monotonic() - began, 3),
                       minimum_available_kib=min((s["available_kib"] for s in space.samples), default=None),
                       stopped_available_kib=shutil.disk_usage(root).free // 1024)
        summary["rows"].sort(key=lambda row: (row["group"], row["name"]))
        write_json(records / "summary.json", summary)
        with (records / "space.jsonl").open("w", encoding="utf-8") as log:
            for sample in space.samples:
                log.write(json.dumps({"at": sample["utc"], "stage": sample["selector"],
                                     "available_kib": sample["available_kib"]}) + "\n")
        seal(out)
        with tarfile.open(fileobj=sys.stdout.buffer, mode="w|") as archive:
            for path in sorted(out.rglob("*")):
                if path.is_file():
                    archive.add(path, arcname=path.relative_to(out).as_posix(), recursive=False)
    raise SystemExit(0 if summary["status"] == "complete" else 2)


def native_receipt(result, group, name, argv, cwd, started, elapsed):
    body = (result.stdout + b"\n" + result.stderr).decode(errors="replace")
    summaries = re.findall(r"^(?:OK(?: \([^\n]+\))?|FAILED(?: \([^\n]+\))?|NO TESTS RAN)$", body, re.M)
    tests = list(map(int, re.findall(r"^Ran (\d+) tests? in ", body, re.M)))

    def count(key):
        return sum(int(number) for line in summaries
                   for number in re.findall(rf"(?:\(|, ){key}=(\d+)\b", line))

    failures = [line[:768] for line in body.splitlines()
                if re.match(r"^(?:FAIL(?::| )|ERROR(?::| )|FAILED |\w*(?:Error|Exception):|fatal: )", line)]
    row = dict(group=group, name=name, argv=argv, cwd=str(cwd), started=started, ended=now(),
               exit=result.returncode, wall_seconds=round(elapsed, 3), tests=sum(tests), summaries=summaries,
               skipped=count("skipped"), errors=count("errors"), failures=count("failures"),
               unexpected_successes=count("unexpected successes"), first_failure_lines=failures[:24])
    row["green"] = (result.returncode == 0 and not any(row[key] for key in
                    ("skipped", "errors", "failures", "unexpected_successes"))
                    and (group not in {"engine", "cross-root", "kit", "kit-supplement"}
                         or len(tests) == 1 and tests[0] > 0 and summaries == ["OK"]))
    return row


def matches_native_baseline(row, prior):
    if prior is None or row["unexpected_successes"]:
        return False

    def cases(lines):
        return set(re.findall(r"^(?:FAIL|ERROR): (\w+)", "\n".join(lines), re.M))

    actual = cases(row["first_failure_lines"])
    return (row["exit"] == prior["exit"] and not row["errors"] and not prior["errors"]
            and row["skipped"] <= prior["skipped"] and row["failures"] <= prior["failures"]
            and row["failures"] == len(actual) and actual <= cases(prior["first_failure_lines"])
            and bool(row["skipped"] or row["failures"]))


def verify_native_remote_receipts(directory):
    """Historic remote layout includes unsealed transport and scratch siblings."""
    expected = {}
    for line in (directory / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest_value, sep, rel = line.partition("  ")
        path = Path(rel)
        require(sep and HASH.fullmatch(digest_value) and path.parts and
                path.parts[0] in {"records", "results"} and ".." not in path.parts and
                path.as_posix() == rel and rel not in expected, "invalid native baseline seal")
        expected[rel] = digest_value
    actual = {}
    for top in ("records", "results"):
        root = directory / top
        require(root.is_dir() and not root.is_symlink(), "native baseline data path is absent")
        for path in root.rglob("*"):
            require(not path.is_symlink(), "native baseline receipt is a symlink")
            if path.is_file():
                actual[path.relative_to(directory).as_posix()] = digest(path)
    require(expected and actual == expected, "native baseline seal does not match retained receipts")
