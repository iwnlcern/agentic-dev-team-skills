"""Staged, sealed batch driver for release-check.py."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
import fcntl
import hashlib
from importlib.machinery import all_suffixes
import json
import os
from pathlib import Path
import re
import runpy
import select
import selectors
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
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


def entry_argv(docker, repo, image, tail, platform, *, common=None, name=None, seal_evidence=None):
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
    if seal_evidence is not None:
        flags += ["--mount", f"type=bind,src={seal_evidence},dst=/seal-evidence"]
        tail = ["python3", "-B", "tools/release-check.py", "guarded",
                "--out", "/seal-evidence/record", "--", *tail]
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


def native_leg(transport, expected, baseline_dir, baseline, tip, tree, bundle, removed, added=frozenset(),
               *, seal_stop=None):
    values = transport.preflight()
    for name, value in expected.items():
        require(values.get(name) == value, f"native {name}: expected {value}, observed {values.get(name)}")
    require(values.get("available_kib", 0) >= 100 * 1024**2, "native start requires 100 GiB")
    verify_seal(baseline_dir)
    result = transport.run_bundle(bundle, tip, tree, 50 * 1024**2)
    require((result["commit"], result["tree"]) == (tip, tree), "native execution has different commit/tree")
    if seal_stop is not None and result.get("seal_stop"):
        seal_stop.update(result["seal_stop"])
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
        record = {"stage": stage, "batch": self.fingerprint, "status": "stop"}
        seal_stop = {}
        try:
            with monitor:
                self.space.open()
                method = {"host-image-admission": self.admission, "mac-checks": self.mac,
                          "full-ordinary": self.full}.get(stage) or getattr(self, stage)
                stage_guard = (self.release.seal_guard(dest, seal_stop)
                               if stage in ("entry", "mac-checks", "full-ordinary") else nullcontext())
                with stage_guard:
                    if stage == "native":
                        method(seal_stop=seal_stop)
                    else:
                        method()
                record["status"] = "pass"
        except BaseException as exc:
            record["blocker"] = str(exc)
            raise
        finally:
            if seal_stop:
                record["seal_stop"] = seal_stop
            with (dest / "space.jsonl").open("w", encoding="utf-8") as stream:
                for sample in self.space.samples:
                    stream.write(json.dumps(sample) + "\n")
            write_json(dest / "stage.json", record)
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

        seal_stops = []
        seal_reasons = {}

        def container(label, tail):
            name = f"adt-batch-{uuid.uuid4().hex}"
            evidence = self.dest / f"{label}-seal"
            evidence.mkdir(mode=0o700)
            command = entry_argv(docker, self.repo, image, tail, platform, common=common, name=name,
                                 seal_evidence=evidence)
            result = self.runner.run(command, self.dest / label, check=False,
                                     cleanup=lambda: Runner(self.repo, self.environ).run(
                                         [docker, "rm", "-f", name], self.dest / (label + "-stop"), check=False))
            record = evidence / "record"
            proof = record / "result.json"
            if not proof.is_file():
                require(result.returncode != 0, f"entry seal guard wrote no receipt at {label}")
                return result
            outcome = read_json(proof)
            require(outcome["argv"] == tail and outcome["exit"] == result.returncode,
                    f"entry seal guard receipt differs at {label}")
            if outcome["command_exit"] is not None:
                require(all((record / f"seal-{point}.json").is_file() for point in ("before", "after")),
                        f"entry seal guard metadata missing at {label}")
            reason = outcome.get("seal_stop")
            if reason is not None:
                seal_reasons[label] = reason
            if reason is not None or outcome["seal_difference"]:
                seal_stops.append(label)
            if outcome["seal_difference"] and outcome["command_exit"] is not None:
                stderr = result.stderr.removesuffix(b"release-check guarded: approval seal metadata changed\n")
                return subprocess.CompletedProcess(result.args, outcome["command_exit"], result.stdout, stderr)
            return result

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
            require(not seal_stops, f"entry approval seal metadata changed: {', '.join(seal_stops)}")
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
            if seal_stops:
                summary["seal_stops"] = seal_stops
            if seal_reasons:
                summary["seal_reasons"] = seal_reasons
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

    def native(self, *, seal_stop=None):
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
                                tip, tree, bundle, removed, added, seal_stop=seal_stop)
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


@contextmanager
def native_seal_guard(repo, records, outcome):
    sys.path.insert(0, str(repo / "tools"))
    try:
        seal_guard = runpy.run_path(str(repo / "tools/release-check.py"))["seal_guard"]
        with seal_guard(records, outcome):
            yield
    finally:
        sys.path.pop(0)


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
    seal_stop = {}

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
        with native_seal_guard(repo, records, seal_stop):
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
        if seal_stop:
            summary["seal_stop"] = seal_stop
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


# Ordinary cadence. The existing staged full path above keeps its own roster
# and receipts. These two stages run independently on their native hosts.
ORDINARY_STAGES = ("debianhome", "mac-witness")
ORDINARY_KINDS = {"verified-red", "custody-fault", "incomplete-run", "driver-error",
                  "seal-difference", "seal-read", "seal-interrupted", "seal-output-refused"}
ORDINARY_SCANNERS = {"relay_engine.tests." + name for name in (
    "test_adt_lint", "test_api_registry", "test_catalogue", "test_e2e_chain",
    "test_records_census", "test_strings_gate",
)}
ORDINARY_FLOORS = {"debianhome": (100 * 1024**2, 50 * 1024**2),
                   "mac-witness": (30_408_704, 20_971_520)}
_ORDINARY_TEST_DIRS = {
    "relay_engine.tests": "tools/relay_engine/tests",
    "tools.kit_tests": "tools/kit_tests",
    "tools.adapters.tests": "tools/adapters/tests",
    "tools.release_check_sampler_tests": "tools/release_check_sampler_tests",
    "tools.release_check_tests": "tools/release_check_tests",
}
# Leave room for nested temporary directories and their socket basename, not
# just for one socket at TMPDIR's root. Darwin has the smaller limit.
_SOCKET_SUFFIX = "/" + "s" * 63


class OrdinaryStop(Refusal):
    def __init__(self, kind, message, **details):
        super().__init__(message)
        self.kind, self.details = kind, details

    def record(self):
        return {"kind": self.kind, "message": str(self), **self.details}


def check_checkout(repo, tip):
    def check(ok, message):
        if not ok:
            raise OrdinaryStop("custody-fault", message)

    def git(*args):
        # Do not let a caller's GIT_DIR, GIT_INDEX_FILE or GIT_WORK_TREE
        # make the checkout proof describe another tree.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
        return subprocess.check_output(["git", "-C", repo, *args], env=env, stderr=subprocess.PIPE)

    check((repo / ".git").exists() and not (repo / ".git").is_symlink(),
          "a Git-backed checkout with .git is required")
    current_mask = os.umask(0o022)
    os.umask(current_mask)
    check(current_mask == 0o022, f"checkout umask must be 022, saw {current_mask:03o}")
    try:
        top = Path(os.fsdecode(git("rev-parse", "--show-toplevel").rstrip(b"\n")))
        check(top.resolve() == repo.resolve(), ".git does not describe this checkout")
        check(git("rev-parse", "HEAD").decode().strip() == tip, "checkout tip does not match the plan")
        for row in git("ls-files", "--stage", "-z").split(b"\0"):
            if not row:
                continue
            header, _, name = row.partition(b"\t")
            mode, _, stage = header.split()
            path = repo / os.fsdecode(name)
            actual = path.lstat().st_mode
            check(stage == b"0", f"unmerged index entry: {os.fsdecode(name)}")
            if mode == b"120000":
                matches = stat.S_ISLNK(actual)
            else:
                expected = {b"100644": 0o644, b"100755": 0o755}.get(mode)
                matches = stat.S_ISREG(actual) and stat.S_IMODE(actual) == expected
            check(matches, f"tracked file mode differs from Git: {os.fsdecode(name)}")
        for entry in git("ls-files", "-v", "-z").split(b"\0"):
            tag, _, name = entry.partition(b" ")
            check(tag != b"S" and not tag.islower(),
                  f"tracked file has an assume-unchanged or skip-worktree flag: {os.fsdecode(name)}")
        # Do not use --exclude-standard. An ignored module can shadow a tracked import.
        suffixes = (*all_suffixes(), ".zip")
        entries = git("ls-files", "--others", "-z", "--",
                      ":(top,glob)*", ":(top,glob)*/__init__.*", ":(top,glob)**/*.pyc", "tools/")
        for name in entries.split(b"\0"):
            path = os.fsdecode(name)
            kind = "under tools" if path.startswith("tools/") else "at the checkout root"
            target = repo / path
            linked_package = target.is_symlink() and (
                (path.startswith("tools/") and target.is_dir()) or
                ("/" not in path and any((target / ("__init__" + suffix)).is_file()
                                         for suffix in suffixes if suffix != ".zip")))
            check(not (path.endswith(suffixes) or linked_package), f"untracked importable file {kind}: {path}")
        check(not git("--no-optional-locks", "-c", "core.filemode=true",
                      "status", "--porcelain", "--untracked-files=no"),
              "tracked checkout contents differ from the pinned tip")
    except (OSError, subprocess.CalledProcessError, ValueError) as error:
        if isinstance(error, OrdinaryStop):
            raise
        raise OrdinaryStop("custody-fault", f"cannot verify Git checkout: {error}") from error


def check_ordinary_disk(root, floor):
    free = shutil.disk_usage(root).free // 1024
    if free < floor:
        raise OrdinaryStop("incomplete-run", f"{root}: available {free} KiB below {floor} KiB",
                           available_kib=free, floor_kib=floor)
    return free


def _socket_probe(root):
    probe = os.fspath(root) + _SOCKET_SUFFIX
    if len(os.fsencode(probe)) >= 104:
        return False
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.bind(probe)
    Path(probe).unlink()
    return True


@contextmanager
def ordinary_scratch(preferred, short_root):
    candidates = dict.fromkeys((Path(preferred), Path(short_root)))
    for parent in candidates:
        try:
            area = tempfile.TemporaryDirectory(prefix="adb-", dir=parent)
        except OSError:
            continue
        with area as name:
            root = Path(name)
            try:
                fits = _socket_probe(root)
            except OSError:
                fits = False
            if fits:
                yield root
                return
    raise OrdinaryStop("custody-fault", "no owned temporary folder fits an AF_UNIX socket path")


def check_ordinary_acl(parent):
    if not parent:
        raise OrdinaryStop("custody-fault", "RELAY_ENGINE_ACL_DIR must name a default-ACL folder")
    parent = Path(parent)
    if not parent.is_absolute():
        raise OrdinaryStop("custody-fault", "RELAY_ENGINE_ACL_DIR must be absolute")
    name = "system.posix_acl_default"
    # Linux POSIX ACL xattr format, version 2. User/group/other object entries.
    value = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, rights, 0xFFFFFFFF) for tag, rights in ((1, 7), (4, 5), (32, 0)))
    try:
        with tempfile.TemporaryDirectory(prefix="adb-acl-", dir=parent) as child:
            target = Path(child)
            os.setxattr(target, name, value)
            if os.getxattr(target, name) != value:
                raise OrdinaryStop("custody-fault", "default ACL readback differs from the probe")
    except (AttributeError, OSError) as error:
        raise OrdinaryStop("custody-fault", f"default ACL set/get failed under {parent}: {error}") from error


def check_ordinary_dependency(folder, tip, plan):
    if not (folder / "SHA256SUMS").is_file():
        raise OrdinaryStop("incomplete-run", "no sealed debianHome stage receipt")
    try:
        verify_seal(folder)
        receipt = read_json(folder / "stage.json")
        require(isinstance(receipt, dict) and receipt.get("stage") == "debianhome"
                and receipt.get("tip") == tip and receipt.get("plan") == plan,
                "debianHome stage receipt has a different stage, tip or plan")
        if receipt.get("status") == "pass":
            require("stop" not in receipt, "debianHome stage has contradictory outcomes")
            return
        stop = receipt.get("stop")
        require(receipt.get("status") == "stop" and isinstance(stop, dict) and
                stop.get("kind") in ORDINARY_KINDS, "invalid debianHome stage outcome")
    except (OSError, ValueError, TypeError) as error:
        raise OrdinaryStop("custody-fault", f"cannot verify debianHome stage custody: {error}") from error
    raise OrdinaryStop("incomplete-run", "debianHome stage did not pass", upstream_kind=stop["kind"])


_ORDINARY_UNITTEST = r"""
import json, sys, unittest
from pathlib import Path
output, mode, *selector = sys.argv[1:]
loader = unittest.TestLoader()
suite = loader.discover(*selector) if mode == "discover" else loader.loadTestsFromName(selector[0])
result = unittest.TextTestRunner().run(suite)
with Path(output).open("x", encoding="utf-8") as receipt:
    json.dump(dict(tests=result.testsRun, failures=[case.id() for case, _ in result.failures],
                   errors=[case.id() for case, _ in result.errors], skipped=len(result.skipped),
                   expected_failures=len(result.expectedFailures),
                   unexpected_successes=[case.id() for case in result.unexpectedSuccesses]), receipt)
raise SystemExit(0 if result.wasSuccessful() and result.testsRun else 1)
"""

_NO_TEST_RECEIPT = object()


def classify_ordinary_step(name, code, evidence=_NO_TEST_RECEIPT):
    if evidence is _NO_TEST_RECEIPT or code not in (0, 1):
        if code:
            raise OrdinaryStop("driver-error", f"{name} exited {code}", step=name, exit=code)
        return
    if evidence is None:
        raise OrdinaryStop("incomplete-run", f"{name} did not produce its unittest receipt", step=name, exit=code)
    counts = ("tests", "skipped", "expected_failures")
    lists = ("failures", "errors", "unexpected_successes")
    if not isinstance(evidence, dict) or set(evidence) != set(counts + lists) or not all(
            type(evidence[k]) is int and evidence[k] >= 0 for k in counts) or not all(
            isinstance(evidence[k], list) and all(isinstance(i, str) and i for i in evidence[k]) for k in lists):
        raise OrdinaryStop("custody-fault", f"{name} has a malformed unittest receipt", step=name, exit=code)
    found = [i for k in lists for i in evidence[k]]
    if found and code == 1:
        raise OrdinaryStop("verified-red", f"{name} has verified failing tests", step=name, exit=code,
                           failing_tests=found)
    if found or code or not evidence["tests"] or evidence["skipped"] or evidence["expected_failures"]:
        raise OrdinaryStop("incomplete-run", f"{name} did not complete a clean unittest run", step=name, exit=code)


def _ordinary_group_members(pgid):
    listing = subprocess.check_output(
        ["/bin/ps", "-axww", "-o", "pid=,pgid=,stat=,lstart=,command="], timeout=2,
        env=dict(os.environ, LC_ALL="C", TZ="UTC0"))
    group = str(pgid).encode()
    return [
        (int(fields[0]), fields[2], b" ".join(fields[3:8]).decode(),
         fields[8].decode(errors="replace"))
        for line in listing.splitlines()
        if len(fields := line.split(None, 8)) == 9 and fields[1] == group and fields[0].isdigit()
    ]


def _ordinary_group_live(pgid, *, ignore=None):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Darwin can report EPERM while init has an orphan zombie to reap.
        pass
    return any(pid != ignore and not state.startswith(b"Z")
               for pid, state, _, _ in _ordinary_group_members(pgid))


def _stop_ordinary_group(pgid, report, *, child=None, leader_start=None, anchor_token=None):
    anchored = anchor_token is not None or isinstance(child, _OrdinaryAnchor)

    def reap():
        if isinstance(child, _OrdinaryAnchor):
            child.process.poll()
        elif child is not None:
            child.poll()

    def ps_fault(error):
        return OrdinaryStop("custody-fault", f"cannot inspect step process group: {error}",
                            process_group=pgid)

    def identify(members):
        live = [member for member in members if not member[1].startswith(b"Z")]
        if live and leader_start is not None and not any(
                pid == pgid and start == leader_start
                and (not anchored or (not state.startswith(b"Z") and anchor_token in command.split()))
                for pid, state, start, command in members):
            raise OrdinaryStop("custody-fault", "cannot identify the recorded step group leader",
                               process_group=pgid)
        return live

    reap()
    fault = None
    try:
        members = _ordinary_group_members(pgid)
    except (OSError, subprocess.SubprocessError) as error:
        fault = ps_fault(error)
        # Recovery cannot signal a group that it could not identify. A
        # current driver can still stop the group of its own known child.
        if child is None:
            raise fault from error
    else:
        live = identify(members)
        if child is None or child.poll() is not None:
            report["leftovers"] = [{"pid": pid, "command": command} for pid, _, _, command in live
                                   if not anchored or pid != pgid]
        if not live:
            report["empty"] = True
            return

    for sig, grace in ((signal.SIGTERM, 1), (signal.SIGKILL, 3)):
        if child is None and sig == signal.SIGKILL:
            try:
                live = identify(_ordinary_group_members(pgid))
            except (OSError, subprocess.SubprocessError) as error:
                raise ps_fault(error) from error
            if not live:
                report["empty"] = True
                break
        try:
            os.killpg(pgid, sig)
        except ProcessLookupError:
            report["empty"] = True
            break
        except PermissionError:
            pass
        except OSError as error:
            fault = fault or OrdinaryStop("custody-fault", f"cannot signal step process group: {error}",
                                          process_group=pgid)
        deadline = time.monotonic() + grace
        while True:
            reap()
            try:
                # The anchor ignores TERM and keeps the group identifiable.
                # Once only the anchor remains, KILL closes the group.
                live = _ordinary_group_live(pgid, ignore=pgid if anchored and sig == signal.SIGTERM else None)
            except (OSError, subprocess.SubprocessError) as error:
                fault = fault or ps_fault(error)
                if child is None:
                    raise fault from error
                break
            if not live:
                if not anchored or sig == signal.SIGKILL:
                    report["empty"] = True
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.025)
        if report.get("empty"):
            break
    if fault is not None:
        raise fault
    if not report.get("empty"):
        raise OrdinaryStop("incomplete-run", "step process group did not become empty",
                           process_group=pgid)


_ORDINARY_ANCHOR = """
import os, signal, subprocess, sys
status = int(sys.argv[1])
if sys.stdin.buffer.read(1) != b'g':
    raise SystemExit(0)
# Keep the group leader alive after the workload exits. This pins the
# group identity until the current or recovery driver stops the group.
signal.signal(signal.SIGTERM, lambda *_: None)
try:
    code = subprocess.call(sys.argv[3:], stdin=subprocess.DEVNULL)
except OSError as error:
    print(error, file=sys.stderr)
    code = 127
try:
    os.write(status, str(code).encode())
except BrokenPipeError:
    pass
finally:
    os.close(status)
os.close(1)
os.close(2)
while True:
    signal.pause()
"""


class _OrdinaryAnchor:
    def __init__(self, process, status):
        self.process, self.status = process, status
        self.pid, self.stderr = process.pid, process.stderr
        self.code = None

    def poll(self):
        if self.code is None:
            try:
                raw = os.read(self.status, 32)
            except BlockingIOError:
                raw = b""
            if raw:
                self.code = int(raw)
            else:
                self.code = self.process.poll()
        return self.code

    def wait(self, timeout):
        select.select([self.status], [], [], timeout)
        code = self.poll()
        if code is None:
            raise subprocess.TimeoutExpired(self.process.args, timeout)
        return code


@contextmanager
def _ordinary_child(argv, repo, env, stdout, claim):
    if claim is None:
        with subprocess.Popen(argv, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                              stdout=stdout, stderr=subprocess.PIPE, start_new_session=True) as child:
            yield child
        return

    status, writer = os.pipe()
    try:
        os.set_blocking(status, False)
        token = uuid.uuid4().hex
        launch = [sys.executable, "-I", "-B", "-S", "-c", "exec(" + repr(_ORDINARY_ANCHOR) + ")",
                  str(writer), token, *argv]
        with subprocess.Popen(launch, cwd=repo, env=env, stdin=subprocess.PIPE, pass_fds=(writer,),
                              stdout=stdout, stderr=subprocess.PIPE, start_new_session=True) as process:
            os.close(writer)
            writer = None
            assert process.stdin is not None
            try:
                # The workload cannot start before its anchor is recorded.
                # A driver that dies sooner closes the pipe without releasing it.
                claim.step_started(process.pid, token)
                process.stdin.write(b"g")
            finally:
                process.stdin.close()
            yield _OrdinaryAnchor(process, status)
    finally:
        os.close(status)
        if writer is not None:
            os.close(writer)


def run_ordinary_step(argv, repo, env, out, guard=lambda: None, *, claim=None, classify=None):
    out.mkdir(exist_ok=True)
    write_json(out / "argv.json", {"argv": list(map(os.fspath, argv)), "cwd": str(repo)})
    write_json(out / "start.json", now())
    code = 127
    try:
        with (out / "stdout").open("wb") as stdout, (out / "stderr").open("wb") as stderr, \
             (out / "stderr-timeline.jsonl").open("w", encoding="utf-8", buffering=1) as timeline:
            def record(line):
                timeline.write(json.dumps({"at": now(), "text": line.decode(errors="replace")}) + "\n")

            with _ordinary_child(argv, repo, env, stdout, claim) as child, \
                 selectors.DefaultSelector() as selector:
                assert child.stderr is not None
                fd = child.stderr.fileno()
                os.set_blocking(fd, False)
                selector.register(child.stderr, selectors.EVENT_READ)
                remaining, eof = b"", False
                last_guard = time.monotonic()

                def drain():
                    nonlocal remaining, eof
                    try:
                        data = os.read(fd, 65_536)
                    except BlockingIOError:
                        return False
                    if data:
                        stderr.write(data)
                        lines = (remaining + data).split(b"\n")
                        remaining = lines.pop()
                        for line in lines:
                            record(line + b"\n")
                    else:
                        eof = True
                    return True

                group = {"pgid": child.pid, "leftovers": []}

                def stop_after_classification(fault):
                    if classify is not None:
                        try:
                            classify(code)
                        except OrdinaryStop as classified:
                            if classified.kind == "verified-red":
                                raise
                    raise fault

                group_fault = None
                try:
                    try:
                        while child.poll() is None:
                            if eof:
                                try:
                                    child.wait(timeout=0.5)
                                except subprocess.TimeoutExpired:
                                    pass
                            elif selector.select(timeout=0.5):
                                drain()
                            if time.monotonic() - last_guard >= 2:
                                guard()
                                last_guard = time.monotonic()
                    finally:
                        try:
                            _stop_ordinary_group(child.pid, group, child=child)
                        except OrdinaryStop as error:
                            group_fault = error
                            group["fault"] = error.record()
                        finally:
                            code = child.poll()
                            if claim is not None and group.get("empty"):
                                claim.step_finished()
                            write_json(out / "group.json", group)
                    if group_fault is not None:
                        stop_after_classification(group_fault)
                    # A quiet select does not establish open stderr. After the
                    # group is gone, read its final buffered bytes and EOF.
                    while not eof:
                        if not drain():
                            fault = OrdinaryStop("incomplete-run", "stderr remained open outside the step group",
                                                 exit=code)
                            group["stderr_fault"] = fault.record()
                            write_json(out / "group.json", group)
                            stop_after_classification(fault)
                    guard()
                finally:
                    if remaining:
                        record(remaining)
    except OSError as error:
        raise OrdinaryStop("driver-error", f"cannot run {argv[0]}: {error}", exit=code) from error
    finally:
        write_json(out / "end.json", now())
        (out / "exit").write_text(f"{code}\n", encoding="utf-8")
    return code


def ordinary_power_events(raw, start, end):
    events = []
    for line in raw.splitlines():
        match = re.match(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d [+-]\d{4})\s+(Sleep|Wake|DarkWake)\s", line)
        if match and start.replace(microsecond=0) <= datetime.strptime(
                match[1], "%Y-%m-%d %H:%M:%S %z") <= end:
            events.append(line)
    return events


@contextmanager
def ordinary_power(out):
    def assertion(child):
        answer = subprocess.check_output(["/usr/bin/pmset", "-g", "assertions"],
                                         timeout=15, text=True)
        return child.poll() is None and bool(re.search(
            rf"pid {child.pid}\(caffeinate\).*PreventUserIdleSystemSleep", answer))

    started = datetime.now(timezone.utc)
    with (out / "caffeinate.stderr").open("wb") as err, subprocess.Popen(
            ["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=err, start_new_session=True) as child:
        primary_stop = False
        try:
            for _ in range(10):
                if assertion(child):
                    break
                time.sleep(0.1)
            else:
                raise OrdinaryStop("incomplete-run", "owned caffeinate assertion did not start")
            yield child
            if not assertion(child):
                raise OrdinaryStop("incomplete-run", "owned caffeinate assertion was lost")
        except BaseException:
            primary_stop = True
            raise
        finally:
            ended = datetime.now(timezone.utc)
            terminate(child)
            report = {"start": started.isoformat(), "end": ended.isoformat(), "events": []}
            fault = None
            try:
                history = subprocess.check_output(["/usr/bin/pmset", "-g", "log"],
                                                  timeout=30, text=True)
                report["events"] = ordinary_power_events(history, started, ended)
                (out / "pmset.log").write_text(history, encoding="utf-8")
                if report["events"]:
                    fault = OrdinaryStop("incomplete-run", "suspend transition inside witness window",
                                         transition_count=len(report["events"]))
            except (OSError, subprocess.SubprocessError, ValueError) as error:
                fault = OrdinaryStop("custody-fault", f"cannot read independent power history: {error}")
            if fault is not None:
                report["fault"] = fault.record()
            write_json(out / "power.json", report)
            if fault is not None and not primary_stop:
                raise fault


def parse_ordinary(config):
    keys(config, {"tip", "linux", "mac"}, {"tip", "linux", "mac"}, where="ordinary plan")
    require(isinstance(config["tip"], str) and OID.fullmatch(config["tip"]), "invalid ordinary tip")
    linux, mac = config["linux"], config["mac"]
    require(linux == "kept" or isinstance(linux, list) and linux and all(
        isinstance(x, str) and x for x in linux), "ordinary linux must name selectors or kept")
    require(isinstance(mac, list) and mac, "ordinary mac must name witnesses")
    for x in mac:
        if isinstance(x, str):
            require(x, "empty Mac witness")
        else:
            keys(x, {"selector", "python"}, {"selector", "python"}, where="Mac witness")
            require(isinstance(x["selector"], str) and x["selector"] and
                    isinstance(x["python"], str) and Path(x["python"]).is_absolute(),
                    "Mac witness interpreter must be absolute")
    return config


def ordinary_roster(release, repo, stage, config, pythons, *, read_tree=True):
    os_leg = "linux" if stage == "debianhome" else "mac"
    native = {}
    if read_tree:
        native = {s.id: s for s in release.selected_steps(release.steps(repo), os_leg, release.exclusions)}
    generators = {name + " --check": ("python", f"tools/{name}", "--check")
                  for name in ("generate-api.py", "generate-plugins.py")}
    grouped = {"kit_tests": "tools.kit_tests", "release_check_sampler_tests": "tools.release_check_sampler_tests"}
    extras = {"check-generate-plugins.py": ("python", "tools/check-generate-plugins.py")}
    picks = config["linux"] if stage == "debianhome" else config["mac"]
    if picks == "kept":
        picks = [i for i in native if i not in grouped]
        for id_, package in grouped.items():
            if id_ in native:
                picks.extend(f"{package}.{p.stem}" for p in sorted(
                    (repo / _ORDINARY_TEST_DIRS[package]).glob("test_*.py")))
    else:
        picks = list(picks)
    if stage == "debianhome":
        picks.extend(sorted(ORDINARY_SCANNERS))
        picks.extend(generators)
        picks.extend(i for i in native if i.startswith("check-"))
    made = {}
    for pick in picks:
        name = pick if isinstance(pick, str) else pick["selector"]
        py = pythons[0] if isinstance(pick, str) else pick["python"]
        key = (name, py)
        if key in made:
            continue
        package, _, module = name.rpartition(".")
        test = None
        if package in _ORDINARY_TEST_DIRS and re.fullmatch(r"test_\w+", module, re.ASCII):
            path = _ORDINARY_TEST_DIRS[package]
            require(not read_tree or (repo / path / (module + ".py")).is_file(),
                    f"missing test selector {name}")
            if read_tree:
                group = package.split(".")[-1]
                if package == "relay_engine.tests":
                    require(name in native, f"test selector not kept on this host: {name}")
                elif package == "tools.adapters.tests":
                    require("test-adapter.sh" in native and
                            f"{path}/{module}.py" in native["test-adapter.sh"].covers,
                            f"test selector not kept on this host: {name}")
                else:
                    require(group in native, f"test selector not kept on this host: {name}")
            test = (["name", name] if package == "relay_engine.tests"
                    else ["discover", path, module + ".py"])
        elif name == "release_check_tests" and name in native:
            test = ["discover", "tools/release_check_tests"]
        if test:
            argv = [py, "-B", "-c", _ORDINARY_UNITTEST]
        elif name in generators or name in extras:
            rule = (generators | extras)[name]
            argv = [py, "-B", *rule[1:]]
            require(not read_tree or (repo / rule[1]).is_file(), f"missing check {name}")
        elif name in native and not native[name].summary:
            argv = [py, "-B", *native[name].argv[1:]]
        elif name == "test-adapter.sh" and name in native:
            argv = list(native[name].argv)
        elif name == "kit_tests" and name in native:
            # A note can name the package. Keep each module in its own process.
            for path in sorted((repo / "tools/kit_tests").glob("test_*.py")):
                full_name = "tools.kit_tests." + path.stem
                made.setdefault((full_name, py), (full_name, [py, "-B", "-c", _ORDINARY_UNITTEST],
                                                 ["discover", "tools/kit_tests", path.name]))
            continue
        else:
            raise Refusal(f"unknown or unqualified ordinary selector: {name}")
        made[key] = (name, argv, test)
    return list(made.values())


@contextmanager
def _without_power():
    yield None


def _ordinary_plan_hash(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def run_ordinary(release, repo, root, config, stage, environ, *, linux_evidence=None, claim=None):
    config = parse_ordinary(config)
    require(stage in ORDINARY_STAGES, "unknown ordinary stage")
    repo, root = repo.resolve(), root.resolve()
    require(not root.is_relative_to(repo), "ordinary stage evidence must be outside the checkout")
    stage_dir = root / stage
    stage_dir.mkdir(parents=True)
    stage_plan = _ordinary_plan_hash(config)
    record = {"stage": stage, "tip": config["tip"], "plan": stage_plan, "start": now(),
              "steps": [], "leftovers": []}
    seal_stop = {}
    stopped = release.stopped
    opening, running = ORDINARY_FLOORS[stage]
    env = {k: v for k, v in environ.items() if not k.startswith("GIT_")}
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=str(repo / "tools"),
               PYTHONWARNINGS="error::ResourceWarning", GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    mac = stage == "mac-witness"
    try:
        if not (sys.platform == "darwin" if mac else sys.platform.startswith("linux")):
            raise OrdinaryStop("custody-fault", f"wrong native host for {stage}")
        check_checkout(repo, config["tip"])
        if mac:
            check_ordinary_dependency(linux_evidence or root / "debianhome", config["tip"], stage_plan)
        else:
            check_ordinary_acl(env.get("RELAY_ENGINE_ACL_DIR"))
        check_ordinary_disk(repo, opening)
        check_ordinary_disk(stage_dir, opening)
        steps = ordinary_roster(release, repo, stage, config, [sys.executable])
        require(steps, "ordinary stage selected no steps")
        short_root = Path("/tmp") if mac else Path.home() / "remote-work"
        preferred = Path(env.get("TMPDIR") or short_root)
        if not mac and not preferred.resolve().is_relative_to(short_root.resolve()):
            preferred = short_root
        results = stage_dir / "engine-results"
        results.mkdir()
        with ordinary_scratch(preferred, short_root) as tmp, \
             (ordinary_power(stage_dir) if mac else _without_power()) as assertion:
            check_ordinary_disk(tmp, opening)
            env.update(TMPDIR=str(tmp), RELAY_ENGINE_RESULTS_ROOT=str(results),
                       RELAY_ENGINE_MATRIX_RUN=str(uuid.uuid4()))

            def guard():
                if stopped() or (assertion and assertion.poll() is not None):
                    raise OrdinaryStop("incomplete-run", "ordinary stage interrupted or sleep assertion lost")
                for path in (repo, stage_dir, tmp):
                    check_ordinary_disk(path, running)

            with release.seal_guard(stage_dir, seal_stop):
                for i, (name, argv, test) in enumerate(steps, 1):
                    guard()
                    out = stage_dir / f"{i:03d}-{name.replace(' ', '-')}"
                    if test:
                        argv = [*argv, str(out / "unittest.json"), *test]
                    def classify(code):
                        evidence = _NO_TEST_RECEIPT
                        if test:
                            receipt = out / "unittest.json"
                            try:
                                evidence = read_json(receipt) if receipt.is_file() else None
                            except (OSError, ValueError) as error:
                                raise OrdinaryStop("custody-fault", f"invalid unittest receipt for {name}: {error}") from error
                        classify_ordinary_step(name, code, evidence)

                    try:
                        code = run_ordinary_step(argv, repo, env, out, guard, claim=claim, classify=classify)
                    finally:
                        record["steps"].append(out.name)
                        group_report = out / "group.json"
                        if group_report.is_file() and read_json(group_report)["leftovers"]:
                            record["leftovers"].append(out.name)
                    classify(code)
                check_checkout(repo, config["tip"])
        record["status"] = "pass"
        return 0
    except OrdinaryStop as stop:
        record.update(status="stop", stop=stop.record())
    except release.seal_error as error:
        fallback = "seal-difference" if isinstance(error, release.seal_difference) else "seal-read"
        record.update(status="stop", stop=OrdinaryStop(seal_stop.get("kind", fallback), str(error)).record())
    except InterruptedError as error:
        kind = "seal-interrupted" if seal_stop.get("kind") == "seal-interrupted" else "driver-error"
        record.update(status="stop", stop=OrdinaryStop(kind, str(error), exit=2).record())
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        exit_code = getattr(error, "returncode", None) or 2
        stop = OrdinaryStop("driver-error", str(error), exit=exit_code)
        record.update(status="stop", stop=stop.record())
    finally:
        if seal_stop:
            record["seal_stop"] = seal_stop
        record["end"] = now()
        write_json(stage_dir / "stage.json", record)
        seal(stage_dir)
    print(f"release-check batch: {record['stop']['kind']}: {record['stop']['message']}", file=sys.stderr)
    return 2


class HostClaim:
    def __init__(self, active, row):
        self.exit = 2
        self.active, self.row = active, row

    def step_started(self, pgid, token):
        members = _ordinary_group_members(pgid)

        leader = next((start for pid, state, start, command in members
                       if pid == pgid and not state.startswith(b"Z") and token in command.split()), None)
        if leader is None:
            raise OrdinaryStop("custody-fault", "cannot identify gated step process group", process_group=pgid)
        self.row["step_group"] = {"pgid": pgid, "leader_start": leader, "anchor_token": token}
        _claim_snapshot(self.active, self.row)

    def step_finished(self):
        self.row.pop("step_group")
        _claim_snapshot(self.active, self.row)


def _claim_snapshot(path, row):
    # Retain the receipt even if the process stops between recording the end
    # and appending the row. The next holder can finish that append.
    pending = path.with_suffix(".next")
    fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(row, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    pending.replace(path)


def _append_claim(path, row):
    data = (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if os.write(fd, data) != len(data):
            raise OSError(f"short write to {path}")
        os.fsync(fd)
    finally:
        os.close(fd)


def _claim_last_id(log):
    if not log.exists():
        return None
    tail = None
    with log.open("rb") as stream:
        for line in stream:
            tail = line
    if tail is None:
        return None
    try:
        row = json.loads(tail)
        require(tail.endswith(b"\n") and isinstance(row, dict) and isinstance(row.get("id"), str),
                "incomplete claim row")
    except (ValueError, TypeError) as error:
        raise Refusal(f"damaged last row of {log}: {error}") from error
    return row["id"]


@contextmanager
def host_claim(folder, seat, tip, stage, *, plan, out, stopped=lambda: False):
    require(isinstance(seat, str) and re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,127}", seat),
            "native cadence requires a valid --seat")
    require(isinstance(tip, str) and OID.fullmatch(tip) and stage in ORDINARY_STAGES,
            "invalid host claim tip or stage")
    require(isinstance(plan, str) and HASH.fullmatch(plan), "invalid host claim plan hash")
    require(Path(out).is_absolute(), "host claim output must be absolute")
    folder.mkdir(mode=0o700, exist_ok=True, parents=True)
    active, log = folder / "active.json", folder / "claims.jsonl"
    fd = os.open(folder / "host.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        warned = False
        while True:
            if stopped():
                raise OrdinaryStop("incomplete-run", "interrupted while waiting for the host lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if not warned:
                    print(f"release-check batch: waiting for {folder / 'host.lock'}", file=sys.stderr)
                    warned = True
                time.sleep(0.2)
        last_id = _claim_last_id(log)
        row = dict(id=uuid.uuid4().hex, seat=seat, tip=tip, stage=stage, plan=plan, out=os.fspath(out),
                   start=now(), end=None, exit=None)
        if active.exists():
            old = read_json(active)
            require(isinstance(old, dict) and isinstance(old.get("id"), str) and
                    all(key in old for key in ("seat", "tip", "stage", "start", "end", "exit")),
                    f"invalid active claim: {active}")
            if "step_group" in old and not old.get("group_recovery", {}).get("empty"):
                group = old["step_group"]
                require(isinstance(group, dict) and type(group.get("pgid")) is int and group["pgid"] > 1
                        and isinstance(group.get("leader_start"), str) and group["leader_start"],
                        f"invalid active step group: {active}")
                recovery = {"pgid": group["pgid"], "leftovers": []}
                token = group.get("anchor_token")
                require(token is None or isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token),
                        f"invalid active step anchor: {active}")
                _stop_ordinary_group(group["pgid"], recovery, leader_start=group["leader_start"], anchor_token=token)
                old["group_recovery"] = recovery
                _claim_snapshot(active, old)
            if old["end"] is None:
                row["previous_missing_end"] = old["id"]
                old["missing_end"] = True
            if last_id != old["id"]:
                _append_claim(log, old)
        _claim_snapshot(active, row)
        claim = HostClaim(active, row)
        try:
            yield claim
        finally:
            row.update(end=now(), exit=claim.exit)
            _claim_snapshot(active, row)
            if "step_group" not in row:
                _append_claim(log, row)
                active.unlink()
    finally:
        os.close(fd)


def run_claimed_ordinary(release, repo, root, config, stage, environ, *, seat, linux_evidence=None):
    config = parse_ordinary(config)
    if stage == "mac-witness" and sys.platform == "darwin":
        folder = Path.home() / ".adt-evidence/v3/host-claims"
    elif stage == "debianhome" and sys.platform.startswith("linux"):
        folder = Path.home() / "remote-work/host-claims"
    else:
        # Preserve the native stage's typed refusal without writing a claim
        # to the wrong host's ledger.
        return run_ordinary(release, repo, root, config, stage, environ, linux_evidence=linux_evidence)
    with host_claim(folder, seat, config["tip"], stage, plan=_ordinary_plan_hash(config),
                    out=root.resolve(), stopped=release.stopped) as claim:
        claim.exit = run_ordinary(release, repo, root, config, stage, environ,
                                  linux_evidence=linux_evidence, claim=claim)
        return claim.exit
