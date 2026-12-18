import argparse
import difflib
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter

DELETE_ACTIONS = {"delete", "move/delete"}
ADD_ACTIONS = {"add", "move/add", "branch"}
MESSAGE_KEYS = {"data", "level", "generic", "severity"}
COLOR = sys.stdout.isatty() and "NO_COLOR" not in os.environ
IS_WINDOWS = os.name == "nt"

DEFAULT_CPP_CONFIG_NAMES = ("Linux", "Win32", "Mac")
CPP_SETTINGS = ("compilerPath", "compilerArgs", "cStandard", "cppStandard", "intelliSenseMode", "configurationProvider", "compileCommands")
SOURCE_EXTENSIONS = (".cpp", ".cc", ".c", ".h", ".hpp", ".inl")
BUILD_CONFIG_SUFFIXES = (".Build.cs", ".Target.cs", ".uplugin", ".uproject")
MANIFEST_SKIPPED_DIRS = {"Binaries", "Intermediate", "Saved", "DerivedDataCache", "Content", "ThirdParty"}
CLEAN_DIRS = ("Binaries", "Intermediate", "Saved", "DerivedDataCache")
PLUGIN_CLEAN_DIRS = ("Binaries", "Intermediate")
MAX_LISTED_CHANGES = 5
GENERATED_DIRS = ("Binaries", "Intermediate", "DerivedDataCache", "Saved")
CPP_INDEX_EXCLUDED_DIRS = ("Engine/Content", "Engine/Extras", "**/.vscode")
CLANGD_EXTENSION = "llvm-vs-code-extensions.vscode-clangd"

# Matches ".vscode/compileCommands_" or ".vscode\\compileCommands_" (JSON-escaped backslash) so the OS folder can be inserted between them
ESCAPED_COMMANDS_PATH = re.compile(r"(\.vscode)(\\\\|/)(compileCommands_)")
RAW_COMMANDS_PATH = re.compile(r"(\.vscode)([\\/])(compileCommands_)")


def paint(code, text):
    if not COLOR:
        return text

    return f"\033[{code}m{text}\033[0m"


class PitError(Exception):
    pass


class P4Error(PitError):
    pass


def p4(*args, stdin_lines=None):
    cmd = ["p4", "-Mj", "-ztag"]

    if stdin_lines is not None:
        cmd += ["-x", "-"]

    cmd += list(args)
    proc = subprocess.run(
        cmd,
        input="\n".join(stdin_lines) + "\n" if stdin_lines is not None else None,
        capture_output=True,
        text=True,
    )
    records = []
    errors = []

    for line in (proc.stdout + proc.stderr).splitlines():
        line = line.strip()

        if not line:
            continue

        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            errors.append(line)
            continue

        if record.get("severity", 0) >= 3:
            errors.append(record.get("data", "").strip())
        elif not set(record) <= MESSAGE_KEYS:
            records.append(record)

    if errors:
        raise P4Error("\n".join(errors))

    return records


def p4_text(*args, stdin_lines=None):
    cmd = ["p4"]

    if stdin_lines is not None:
        cmd += ["-x", "-"]

    cmd += list(args)
    proc = subprocess.run(
        cmd,
        input="\n".join(stdin_lines) + "\n" if stdin_lines is not None else None,
        capture_output=True,
        text=True,
        errors="replace",
    )

    return proc.stdout


def p4_passthrough(*args):
    return subprocess.run(["p4", *args]).returncode


def client_info():
    info = p4("info")[0]
    client = info.get("clientName", "*unknown*")

    if client == "*unknown*":
        raise P4Error("not inside a Perforce client workspace (check P4CLIENT)")

    return info


def to_spec(path):
    if os.path.isdir(path):
        return os.path.join(path, "...")

    return path


def first_line(text):
    text = (text or "").strip()

    return text.splitlines()[0] if text else ""


class Changelist:
    def __init__(self, number, desc=""):
        self.number = number
        self.desc = desc
        self.staged = []
        self.unstaged = []


class File:
    def __init__(self, record, change):
        self.depot = record["depotFile"]
        self.local = record["clientFile"]
        self.action = record["action"]
        self.change = change


class Status:
    def __init__(self, info):
        self.client = info["clientName"]
        self.user = info["userName"]
        self.stream = info.get("clientStream")
        spec = f"//{self.client}/..."
        self.opened = [
            File(r, r["change"])
            for r in p4("fstat", "-Ro", "-T", "depotFile,clientFile,action,change", spec)
        ]
        self.pending = {
            c["change"]: c.get("desc", "")
            for c in p4("changes", "-s", "pending", "-l", "-c", self.client)
        }
        shelved_cls = {c["change"] for c in p4("changes", "-s", "shelved", "-c", self.client)}
        numbered = {f.change for f in self.opened if f.change != "default"} | shelved_cls
        self.changelists = [
            Changelist(n, first_line(self.pending.get(n))) for n in sorted(numbered, key=int)
        ]
        self.default = Changelist("default")
        self.default.unstaged = [f for f in self.opened if f.change == "default"]

        for cl in self.changelists:
            if cl.number in shelved_cls:
                records = p4(
                    "fstat", "-Rs", "-e", cl.number, "-T", "depotFile,clientFile,action", spec
                )
                cl.staged = [File(r, cl.number) for r in records]

            self._compare(cl)

    def _compare(self, cl):
        shelved = {f.depot: f for f in cl.staged}
        mine = [f for f in self.opened if f.change == cl.number]
        to_diff = [
            f
            for f in mine
            if f.depot in shelved
            and f.action == shelved[f.depot].action
            and f.action not in DELETE_ACTIONS
        ]
        diff_status = {}

        if to_diff:
            records = p4(
                "diff", "-f", "-sl", stdin_lines=[f"{f.depot}@={cl.number}" for f in to_diff]
            )
            diff_status = {r["depotFile"]: r["status"] for r in records}

        for f in mine:
            shelf = shelved.get(f.depot)

            if shelf is None or shelf.action != f.action:
                cl.unstaged.append(f)
            elif f.action not in DELETE_ACTIONS and diff_status.get(f.depot) != "same":
                cl.unstaged.append(f)

    def all_changelists(self):
        return [*self.changelists, self.default]

    def find(self, number):
        for cl in self.changelists:
            if cl.number == number:
                return cl

        return None


def path_filter(paths):
    if not paths:
        return lambda f: True

    roots = [os.path.abspath(p) for p in paths]

    def matches(f):
        return any(f.local == r or f.local.startswith(r.rstrip("/") + "/") for r in roots)

    return matches


def rel(path):
    return os.path.relpath(path)


def print_files(files, color):
    for f in sorted(files, key=lambda f: f.local):
        print(paint(color, f"\t{f.action + ':':<14}{rel(f.local)}"))


def page(text):
    if not text:
        return

    if not sys.stdout.isatty():
        sys.stdout.write(text)

        return

    try:
        subprocess.run(
            shlex.split(os.environ.get("PAGER", "less -FRX")), input=text, text=True
        )
    except FileNotFoundError:
        sys.stdout.write(text)


def colorize_diff(text):
    out = []

    for line in text.splitlines():
        if line.startswith(("====", "+++", "---")):
            line = paint("1", line)
        elif line.startswith("+"):
            line = paint("32", line)
        elif line.startswith("-"):
            line = paint("31", line)
        elif line.startswith("@@"):
            line = paint("36", line)

        out.append(line)

    return "\n".join(out) + "\n" if out else ""


def confirm(prompt):
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def cmd_status(args):
    status = Status(client_info())
    keep = path_filter(args.paths)
    header = f"On client {status.client}"

    if status.stream:
        header += f" ({status.stream})"

    print(header)
    shown = False

    for cl in status.changelists:
        staged = [f for f in cl.staged if keep(f)]
        unstaged = [f for f in cl.unstaged if keep(f)]

        if not staged and not unstaged:
            continue

        shown = True
        print()
        print(paint("1", f"Changelist {cl.number}") + (f": {cl.desc}" if cl.desc else ""))

        if staged:
            print("  Shelved:")
            print_files(staged, "32")

        if unstaged:
            print("  Not shelved:")
            print_files(unstaged, "31")

    unstaged = [f for f in status.default.unstaged if keep(f)]

    if unstaged:
        shown = True
        print()
        print(paint("1", "Default changelist") + " (cannot be shelved, move with `pit mv <path> <CL>`)")
        print_files(unstaged, "33")

    if args.untracked:
        specs = [to_spec(p) for p in args.paths] or ["..."]
        records = p4("reconcile", "-n", "-m", *specs)
        untracked = [File(r, None) for r in records]

        if untracked:
            shown = True
            print()
            print(paint("1", "Not opened") + " (open with `p4 reconcile -c <CL> <path>`)")
            print_files(untracked, "35")

    if not shown:
        print("\nnothing opened, nothing shelved")

    project = find_unreal_project()
    changes = project_file_changes(project) if project else None

    if changes:
        print()
        print_project_file_changes(changes)
        print(paint("33", "run `pit gen` to regenerate them"))

    return 0


def cmd_add(args):
    status = Status(client_info())
    keep = path_filter(args.paths)
    skipped = [f for f in status.default.unstaged if keep(f)]
    total = 0

    if skipped:
        print(
            paint("33", f"skipping {len(skipped)} file(s) in the default changelist"),
            file=sys.stderr,
        )

    for cl in status.changelists:
        files = [f for f in cl.unstaged if keep(f)]

        if not files:
            continue

        total += len(files)

        if args.dry_run:
            print(f"would shelve in {cl.number}:")
            print_files(files, "32")
            continue

        p4("shelve", "-f", "-c", cl.number, stdin_lines=[f.depot for f in files])
        print(f"shelved {len(files)} file(s) in {cl.number}")

    if total == 0:
        print("nothing to shelve")

    return 0


def restore_staged(status, keep, dry_run):
    total = 0

    for cl in status.changelists:
        files = [f for f in cl.staged if keep(f)]

        if not files:
            continue

        total += len(files)

        if dry_run:
            print(f"would unshelve from {cl.number}:")
            print_files(files, "31")
            continue

        p4("shelve", "-d", "-c", cl.number, stdin_lines=[f.depot for f in files])
        print(f"removed {len(files)} file(s) from the {cl.number} shelf")

    return total


def restore_worktree(status, keep, dry_run):
    from_shelf = []
    to_revert = []

    for cl in status.all_changelists():
        shelved = {f.depot: f for f in cl.staged}

        for f in cl.unstaged:
            if not keep(f):
                continue

            shelf = shelved.get(f.depot)

            if shelf and shelf.action == f.action and f.action not in DELETE_ACTIONS:
                from_shelf.append(f)
            else:
                to_revert.append(f)

    if dry_run:
        if from_shelf:
            print("would restore from shelf:")
            print_files(from_shelf, "32")

        if to_revert:
            print("would revert:")
            print_files(to_revert, "31")

        return len(from_shelf) + len(to_revert)

    for f in from_shelf:
        p4("print", "-q", "-o", f.local, f"{f.depot}@={f.change}")

    if from_shelf:
        print(f"restored {len(from_shelf)} file(s) from their shelf")

    if to_revert:
        p4("revert", stdin_lines=[f.depot for f in to_revert])
        print(f"reverted {len(to_revert)} file(s)")

    return len(from_shelf) + len(to_revert)


def cmd_restore(args):
    status = Status(client_info())
    keep = path_filter(args.paths)

    if args.staged:
        total = restore_staged(status, keep, args.dry_run)
    else:
        total = restore_worktree(status, keep, args.dry_run)

    if total == 0:
        print("nothing to restore")

    return 0


def new_file_diff(f):
    header = paint("1", f"==== {rel(f.local)} (new file) ====") + "\n"

    try:
        with open(f.local, encoding="utf-8") as fh:
            lines = fh.readlines()
    except (UnicodeDecodeError, OSError):
        return header + "Binary or unreadable file\n"

    body = "".join(difflib.unified_diff([], lines, "/dev/null", rel(f.local)))

    return header + colorize_diff(body)


def cmd_diff(args):
    status = Status(client_info())
    keep = path_filter(args.paths)
    chunks = []

    if args.staged:
        for cl in status.changelists:
            wanted = {f.depot for f in cl.staged if keep(f)}

            if not wanted:
                continue

            text = p4_text("describe", "-S", "-du", cl.number)
            sections = re.split(r"^(?===== )", text, flags=re.M)[1:]

            for section in sections:
                depot = section[5:].split("#", 1)[0]

                if depot in wanted:
                    chunks.append(colorize_diff(section))

        page("".join(chunks))

        return 0

    vs_have = []

    for cl in status.all_changelists():
        shelved = {f.depot: f for f in cl.staged}
        vs_shelf = []

        for f in cl.unstaged:
            if not keep(f):
                continue

            shelf = shelved.get(f.depot)

            if f.action in DELETE_ACTIONS:
                chunks.append(paint("1", f"==== {rel(f.local)} (deleted) ====") + "\n")
            elif shelf and shelf.action == f.action:
                vs_shelf.append(f"{f.depot}@={cl.number}")
            elif f.action in ADD_ACTIONS:
                chunks.append(new_file_diff(f))
            else:
                vs_have.append(f.depot)

        if vs_shelf:
            chunks.append(colorize_diff(p4_text("diff", "-f", "-du", stdin_lines=vs_shelf)))

    if vs_have:
        chunks.append(colorize_diff(p4_text("diff", "-du", stdin_lines=vs_have)))

    page("".join(chunks))

    return 0


def cmd_mv(args):
    *paths, target = args.args
    status = Status(client_info())

    if target != "default" and target not in status.pending:
        raise P4Error(f"{target} is not a pending changelist on this client")

    keep = path_filter(paths)
    files = [f for f in status.opened if keep(f) and f.change != target]

    if not files:
        print("nothing to move")

        return 0

    p4("reopen", "-c", target, stdin_lines=[f.depot for f in files])
    print(f"moved {len(files)} file(s) to {target}")
    moved = {f.depot for f in files}

    for cl in status.changelists:
        still = [f for f in cl.staged if f.depot in moved]

        if still:
            print(
                paint("33", f"{len(still)} file(s) are still shelved in {cl.number}, "
                      "drop them with `pit restore --staged <path>`"),
                file=sys.stderr,
            )

    return 0


def cmd_new(args):
    info = client_info()
    description = "\n".join(f"\t{line}" for line in args.message.splitlines() or [""])
    spec = (
        "Change: new\n\n"
        f"Client: {info['clientName']}\n\n"
        f"User: {info['userName']}\n\n"
        "Status: new\n\n"
        f"Description:\n{description}\n"
    )
    proc = subprocess.run(["p4", "change", "-i"], input=spec, capture_output=True, text=True)
    match = re.search(r"Change (\d+) created", proc.stdout)

    if not match:
        raise P4Error(proc.stderr.strip() or proc.stdout.strip())

    number = match.group(1)
    print(number)

    if args.paths:
        status = Status(info)
        keep = path_filter(args.paths)
        files = [f for f in status.opened if keep(f)]

        if files:
            p4("reopen", "-c", number, stdin_lines=[f.depot for f in files])
            print(f"moved {len(files)} file(s) to {number}", file=sys.stderr)

    return 0


def cmd_pull(args):
    specs = [to_spec(p) for p in args.paths]
    flags = ["-n"] if args.dry_run else []
    print("syncing...", file=sys.stderr)
    records = p4("sync", *flags, *specs)
    counts = Counter(r.get("action", "updated") for r in records)

    if not records:
        print("already up to date")
    else:
        verb = "would sync" if args.dry_run else "synced"
        summary = ", ".join(f"{n} {action}" for action, n in sorted(counts.items()))
        print(f"{verb} {len(records)} file(s): {summary}")

    if args.dry_run:
        return 0

    conflicts = p4("resolve", "-n", *specs)

    if conflicts:
        print()
        print(paint("1", "Needs resolve") + " (run `p4 resolve -am`, then resolve the rest in P4V)")

        for r in conflicts:
            print(paint("31", f"\t{rel(r['clientFile'])}"))

    return 0


def cmd_commit(args):
    status = Status(client_info())
    cl = status.find(args.change)

    if cl is None:
        raise P4Error(f"{args.change} has no opened or shelved files on this client")

    opened = [f for f in status.opened if f.change == cl.number]
    opened_depots = {f.depot for f in opened}
    orphaned = [f for f in cl.staged if f.depot not in opened_depots]

    if orphaned:
        print("these files are shelved but no longer opened, submitting would drop them:")
        print_files(orphaned, "31")

        return 1

    if not opened:
        raise P4Error(f"{cl.number} has no opened files")

    if cl.unstaged and not args.force:
        print("these files have local changes that aren't shelved (run `pit add` or pass --force):")
        print_files(cl.unstaged, "31")

        return 1

    if p4("resolve", "-n", "-c", cl.number):
        raise P4Error(f"{cl.number} has files that need resolving, run `pit pull` first")

    desc = first_line(args.message) if args.message else cl.desc
    print(paint("1", f"Changelist {cl.number}") + (f": {desc}" if desc else ""))
    print_files(opened, "32")

    if not args.yes and not confirm(f"submit {len(opened)} file(s) to {status.stream or 'the depot'}?"):
        print("aborted")

        return 1

    if args.message:
        spec = p4_text("--field", f"Description={args.message}", "change", "-o", cl.number)
        subprocess.run(["p4", "change", "-i"], input=spec, text=True, check=True, capture_output=True)

    shelved = [f.depot for f in cl.staged]

    if shelved:
        p4("shelve", "-d", "-c", cl.number)

    rc = p4_passthrough("submit", "-c", cl.number)

    if rc != 0 and shelved:
        p4("shelve", "-f", "-c", cl.number, stdin_lines=shelved)
        print(paint("33", "submit failed, the shelf was restored"), file=sys.stderr)

    return rc


def cmd_log(args):
    info = client_info()
    specs = [to_spec(p) for p in args.paths] or [f"//{info['clientName']}/..."]
    records = p4("changes", "-s", "submitted", "-l", "-m", str(args.max_count), *specs)
    records.sort(key=lambda r: int(r["change"]), reverse=True)
    out = []

    for r in records[: args.max_count]:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(r["time"])))

        if args.oneline:
            out.append(f"{paint('33', r['change'])} {first_line(r.get('desc'))}")
            continue

        out.append(paint("33", f"change {r['change']}"))
        out.append(f"Author: {r['user']}")
        out.append(f"Date:   {when}")
        out.append("")
        out.extend(f"    {line}" for line in r.get("desc", "").rstrip().splitlines())
        out.append("")

    page("\n".join(out) + "\n" if out else "")

    return 0


class UnrealProject:
    def __init__(self, root, uproject):
        self.root = root
        self.uproject = uproject
        self.name = os.path.splitext(os.path.basename(uproject))[0]
        self.project_dir = os.path.dirname(uproject)
        self.platform = "Win64" if IS_WINDOWS else "Linux"
        self.vscode_dir = os.path.join(root, ".vscode")
        self.platform_vscode_dir = os.path.join(self.vscode_dir, self.platform)
        self.manifest_file = os.path.join(self.platform_vscode_dir, "manifest.json")
        # Outside platform_vscode_dir, which `pit gen` deletes, so clangd's background index survives a regenerate
        self.clangd_dir = os.path.join(self.vscode_dir, "clangd", self.platform)

    def batch_file(self, name):
        if IS_WINDOWS:
            return os.path.join(self.root, "Engine", "Build", "BatchFiles", f"{name}.bat")

        return os.path.join(self.root, "Engine", "Build", "BatchFiles", "Linux", f"{name}.sh")

    def script_command(self, path, *args):
        if IS_WINDOWS:
            return ["cmd", "/c", path, *args]

        return ["bash", path, *args]


def find_unreal_project():
    current = os.path.abspath(os.getcwd())

    while True:
        if os.path.isdir(os.path.join(current, "Engine", "Build", "BatchFiles")):
            uprojects = sorted(glob.glob(os.path.join(current, "*", "*.uproject")))
            uprojects = [p for p in uprojects if os.path.basename(os.path.dirname(p)) != "Engine"]

            if len(uprojects) == 1:
                return UnrealProject(current, uprojects[0])

            if len(uprojects) > 1:
                names = ", ".join(os.path.relpath(p, current) for p in uprojects)
                raise PitError(f"found more than one .uproject in {current}: {names}")

            return None

        parent = os.path.dirname(current)

        if parent == current:
            return None

        current = parent


def require_unreal_project():
    project = find_unreal_project()

    if project is None:
        raise PitError("not inside an Unreal Engine source tree with a .uproject")

    return project


def linux_sdk_version(project):
    sdk_file = os.path.join(project.root, "Engine", "Config", "Linux", "Linux_SDK.json")

    try:
        with open(sdk_file, encoding="utf-8") as fh:
            return json.load(fh)["MainVersion"]
    except (OSError, ValueError, KeyError):
        return None


def link_in_tree_toolchain(project, env):
    version = linux_sdk_version(project)
    toolchain = env.get("LINUX_MULTIARCH_ROOT")

    if IS_WINDOWS or not version or not toolchain:
        return

    link = os.path.join(project.root, "Engine", "Extras", "ThirdPartyNotUE", "SDKs", "HostLinux", "Linux_x64", version)

    if os.path.lexists(link):
        return

    os.makedirs(os.path.dirname(link), exist_ok=True)
    os.symlink(toolchain.rstrip(os.sep), link)
    print(f"linked {os.path.relpath(link)} -> {toolchain.rstrip(os.sep)}", file=sys.stderr)


def unreal_env(project):
    env = dict(os.environ)

    if IS_WINDOWS or env.get("LINUX_MULTIARCH_ROOT"):
        return env

    version = linux_sdk_version(project)

    if not version:
        return env

    toolchains = os.environ.get("PIT_TOOLCHAINS_DIR", os.path.expanduser("~/libs/toolchains"))
    toolchain = os.path.join(toolchains, version)

    if os.path.isdir(toolchain):
        env["LINUX_MULTIARCH_ROOT"] = toolchain + os.sep
    else:
        print(paint("33", f"toolchain {version} not found in {toolchains}, set LINUX_MULTIARCH_ROOT"), file=sys.stderr)

    return env


def build_manifest(project):
    sources = []
    configs = {}

    for dir_path, dir_names, file_names in os.walk(project.project_dir):
        dir_names[:] = [d for d in dir_names if d not in MANIFEST_SKIPPED_DIRS and not d.startswith(".")]

        for file_name in file_names:
            path = os.path.join(dir_path, file_name)
            relative = os.path.relpath(path, project.root).replace(os.sep, "/")

            if file_name.endswith(SOURCE_EXTENSIONS):
                sources.append(relative)
            elif file_name.endswith(BUILD_CONFIG_SUFFIXES):
                with open(path, "rb") as fh:
                    configs[relative] = hashlib.sha1(fh.read()).hexdigest()

    return {"sources": sorted(sources), "configs": configs}


def project_file_changes(project):
    if not os.path.exists(project.manifest_file):
        return None

    with open(project.manifest_file, encoding="utf-8") as fh:
        saved = json.load(fh)

    current = build_manifest(project)
    saved_sources = set(saved["sources"])
    current_sources = set(current["sources"])
    changes = [f"added {p}" for p in sorted(current_sources - saved_sources)]
    changes += [f"removed {p}" for p in sorted(saved_sources - current_sources)]

    for path in sorted(set(saved["configs"]) | set(current["configs"])):
        if saved["configs"].get(path) != current["configs"].get(path):
            changes.append(f"changed {path}")

    return changes


def print_project_file_changes(changes):
    print(paint("33", f"VS Code project files are out of date ({len(changes)} change(s) since `pit gen`):"))

    for change in changes[:MAX_LISTED_CHANGES]:
        print(paint("33", f"\t{change}"))

    if len(changes) > MAX_LISTED_CHANGES:
        print(paint("33", f"\t...and {len(changes) - MAX_LISTED_CHANGES} more"))


def add_sysroot_to_compile_commands(commands_file, sysroot):
    with open(commands_file, encoding="utf-8") as fh:
        entries = json.load(fh)

    for entry in entries:
        arguments = entry.get("arguments", [])

        if arguments and not any(a.startswith("--sysroot") for a in arguments):
            entry["arguments"] = [arguments[0], f"--sysroot={sysroot}", *arguments[1:]]

    with open(commands_file, "w", encoding="utf-8") as fh:
        json.dump(entries, fh)


def split_vscode_files(project):
    workspace_file = os.path.join(project.root, "UE5.code-workspace")
    properties_file = os.path.join(project.vscode_dir, "c_cpp_properties.json")

    if not os.path.exists(workspace_file) or not os.path.exists(properties_file):
        raise PitError("the generator did not write UE5.code-workspace and .vscode/c_cpp_properties.json")

    def insert_platform(match):
        return f"{match.group(1)}{match.group(2)}{project.platform}{match.group(2)}{match.group(3)}"

    with open(properties_file, encoding="utf-8") as fh:
        properties = json.load(fh)

    default_config = next((c for c in properties["configurations"] if c.get("name") in DEFAULT_CPP_CONFIG_NAMES), None)

    if default_config is None:
        raise PitError("no default configuration found in .vscode/c_cpp_properties.json")

    if "compileCommands" not in default_config:
        raise PitError("the generator wrote no IntelliSense data, check Engine/Programs/UnrealBuildTool/Log_GPF.txt (on Linux UBT needs the toolchain under Engine/Extras/ThirdPartyNotUE/SDKs)")

    commands_paths = default_config["compileCommands"]

    if isinstance(commands_paths, str):
        commands_paths = [commands_paths]

    default_config["compileCommands"] = [RAW_COMMANDS_PATH.sub(insert_platform, p) for p in commands_paths]
    kept_names = {os.path.splitext(os.path.basename(p))[0] for p in commands_paths}
    ubt_args = default_config.get("compilerArgs", [])
    sysroot = None

    if "-isysroot" in ubt_args[:-1]:
        index = ubt_args.index("-isysroot")
        sysroot = ubt_args[index + 1]
        default_config["compilerArgs"] = [*ubt_args[:index], f"--sysroot={sysroot}", *ubt_args[index + 2:]]

    if os.path.exists(project.platform_vscode_dir):
        shutil.rmtree(project.platform_vscode_dir)

    os.makedirs(project.platform_vscode_dir)

    for entry in glob.glob(os.path.join(project.vscode_dir, "compileCommands_*")):
        name = os.path.basename(entry)

        if os.path.splitext(name)[0] in kept_names:
            shutil.move(entry, os.path.join(project.platform_vscode_dir, name))
        elif os.path.isdir(entry):
            shutil.rmtree(entry)
        else:
            os.remove(entry)

    for commands_file in glob.glob(os.path.join(project.platform_vscode_dir, "compileCommands_*.json")):
        with open(commands_file, encoding="utf-8") as fh:
            text = fh.read()

        with open(commands_file, "w", encoding="utf-8") as fh:
            fh.write(ESCAPED_COMMANDS_PATH.sub(insert_platform, text))

        if sysroot:
            add_sysroot_to_compile_commands(commands_file, sysroot)

    with open(workspace_file, encoding="utf-8") as fh:
        workspace = json.load(fh)

    settings = workspace.setdefault("settings", {})

    for key in CPP_SETTINGS:
        if key in default_config:
            settings[f"C_Cpp.default.{key}"] = default_config[key]

    terminal_env = settings.get(f"terminal.integrated.env.{'windows' if IS_WINDOWS else 'linux'}", {})
    dotnet_root = terminal_env.get("DOTNET_ROOT")

    if dotnet_root:
        settings["dotnet.dotnetPath"] = dotnet_root
        settings["omnisharp.dotNetCliPaths"] = [dotnet_root]

    settings["dotnet.defaultSolution"] = "disable"
    generated_globs = [f"**/{name}" for name in GENERATED_DIRS]
    settings["C_Cpp.files.exclude"] = {glob_: True for glob_ in (*generated_globs, *CPP_INDEX_EXCLUDED_DIRS)}
    settings["files.watcherExclude"] = {f"{glob_}/**": True for glob_ in generated_globs}
    settings["search.exclude"] = {glob_: True for glob_ in generated_globs}
    output_file = os.path.join(project.root, f"UE5-{project.platform}.code-workspace")

    with open(output_file, "w", encoding="utf-8") as fh:
        json.dump(workspace, fh, indent="\t")

    os.remove(workspace_file)
    os.remove(properties_file)

    with open(project.manifest_file, "w", encoding="utf-8") as fh:
        json.dump(build_manifest(project), fh, indent="\t")

    return output_file


def cmd_build(args):
    project = require_unreal_project()

    if args.shader_worker:
        command = ["ShaderCompileWorker", project.platform, args.config]
    else:
        command = [args.target or f"{project.name}Editor", project.platform, args.config, f"-Project={project.uproject}"]
        changes = project_file_changes(project)

        if changes:
            print_project_file_changes(changes)
            print(paint("33", "run `pit gen` to regenerate them"))
            print()

    print(paint("1", f"building {command[0]} {project.platform} {args.config}"), file=sys.stderr)

    return subprocess.run(project.script_command(project.batch_file("Build"), *command), env=unreal_env(project)).returncode


def cmd_gen(args):
    project = require_unreal_project()
    ignore_file = os.path.join(project.root, ".ignore")
    records = p4("fstat", "-T", "headAction,action", ignore_file) if os.path.exists(ignore_file) else []
    checked_in = bool(records) and records[0].get("headAction") not in DELETE_ACTIONS

    if checked_in and records[0].get("action"):
        raise PitError(".ignore is opened in Perforce, and `pit gen` reverts it afterwards. Shelve or revert your edit first")

    env = unreal_env(project)
    link_in_tree_toolchain(project, env)

    if checked_in:
        p4("edit", ignore_file)

        try:
            os.remove(ignore_file)
        except OSError as e:
            p4("revert", ignore_file)

            raise PitError(f"couldn't remove {ignore_file} after `p4 edit`: {e}")

    try:
        generator = os.path.join(project.root, "GenerateProjectFiles.bat" if IS_WINDOWS else "GenerateProjectFiles.sh")
        rc = subprocess.run(project.script_command(generator, "-vscode"), env=env).returncode
    finally:
        if checked_in:
            p4("revert", ignore_file)

    if rc != 0:
        raise PitError("project file generation failed")

    output_file = split_vscode_files(project)
    print(f"wrote {os.path.relpath(output_file)} and {os.path.relpath(project.platform_vscode_dir)}")

    if args.generator == "clangd":
        database_dir = generate_clang_database(project, env)
        use_clangd(output_file, database_dir)
        print(f"wrote {os.path.relpath(os.path.join(database_dir, 'compile_commands.json'))} and switched the workspace to clangd")

    return 0


def generate_clang_database(project, env):
    database_dir = project.clangd_dir
    os.makedirs(database_dir, exist_ok=True)
    project_glob = project.project_dir.replace(os.sep, "/") + "/..."
    command = project.script_command(
        project.batch_file("Build"),
        "-mode=GenerateClangDatabase",
        f"-Project={project.uproject}",
        f"{project.name}Editor",
        project.platform,
        "Development",
        f"-Include={project_glob}",
        f"-OutputDir={database_dir}",
    )

    if subprocess.run(command, env=env).returncode != 0:
        raise PitError("clang database generation failed")

    return database_dir


def use_clangd(workspace_file, database_dir):
    with open(os.path.join(database_dir, "compile_commands.json"), encoding="utf-8") as fh:
        entries = json.load(fh)

    if not entries:
        raise PitError("the clang database is empty, check that the -Include filter matches the project's source files")

    with open(workspace_file, encoding="utf-8") as fh:
        workspace = json.load(fh)

    settings = workspace["settings"]

    for key in [k for k in settings if k.startswith("C_Cpp.default.")]:
        del settings[key]

    compiler = os.path.normpath(shlex.split(entries[0]["command"])[0])
    clangd = os.path.join(os.path.dirname(compiler), "clangd.exe" if IS_WINDOWS else "clangd")
    arguments = [f"--compile-commands-dir={database_dir}", "--background-index", "--header-insertion=never"]

    if not IS_WINDOWS:
        arguments.append(f"--query-driver={compiler}")

    settings["C_Cpp.intelliSenseEngine"] = "disabled"
    settings["clangd.arguments"] = arguments

    if os.path.exists(clangd):
        settings["clangd.path"] = clangd

    recommendations = workspace.setdefault("extensions", {}).setdefault("recommendations", [])

    if CLANGD_EXTENSION not in recommendations:
        recommendations.append(CLANGD_EXTENSION)

    with open(workspace_file, "w", encoding="utf-8") as fh:
        json.dump(workspace, fh, indent="\t")


def cmd_clean(args):
    project = require_unreal_project()
    targets = [os.path.join(project.project_dir, d) for d in CLEAN_DIRS]

    for d in PLUGIN_CLEAN_DIRS:
        targets += glob.glob(os.path.join(project.project_dir, "Plugins", "**", d), recursive=True)

    targets = sorted(t for t in targets if os.path.isdir(t) and "ThirdParty" not in t.split(os.sep))

    if not targets:
        print("nothing to clean")

        return 0

    for target in targets:
        print(paint("31", f"\t{rel(target)}"))

    if args.dry_run:
        return 0

    if not args.yes and not confirm(f"delete {len(targets)} folder(s)?"):
        print("aborted")

        return 1

    for target in targets:
        shutil.rmtree(target)

    print(f"deleted {len(targets)} folder(s)")

    return 0


COMMANDS = """\
commands:
  st, status [-u] [path...]        show shelved / not shelved files per changelist
  add [-n] <path>...               shelve changed files under <path>
  restore [-n] <path>...           discard local changes (back to the shelf, else revert)
  restore --staged [-n] <path>...  remove files from their shelf
  diff [--staged] [path...]        local vs shelf (or have rev), or shelf vs depot
  mv <path>... <CL|default>        move opened files to another changelist
  new <message> [path...]          create a changelist, optionally moving files into it
  pull [-n] [path...]              sync and list files that need resolving
  commit <CL> [-m msg] [-y]        submit a changelist whose changes are all shelved
  log [-n N] [--oneline] [path...] submitted changes

unreal (run inside an engine source tree, platform from the current OS):
  build [target] [-c config]       build <Project>Editor, or the given target
  build --scw [-c config]          build ShaderCompileWorker only
  gen [vscode|clangd]              generate project files for this OS (clangd: IntelliSense from clangd, not cpptools)
  clean [-n] [-y]                  delete Binaries, Intermediate, Saved, DerivedDataCache

run `pit <command> -h` for details
"""


def build_parser():
    parser = argparse.ArgumentParser(
        prog="pit",
        description="git-flavoured Perforce helpers",
        epilog=COMMANDS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="pit <command> [options]",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)

    st = sub.add_parser("st", aliases=["status"], help="show shelved and unshelved files per changelist")
    st.add_argument("-u", "--untracked", action="store_true", help="also list changed files that aren't opened (scans cwd or the given paths)")
    st.add_argument("paths", nargs="*")
    st.set_defaults(func=cmd_status)

    add = sub.add_parser("add", help="shelve changed files under the given paths")
    add.add_argument("-n", "--dry-run", action="store_true")
    add.add_argument("paths", nargs="+")
    add.set_defaults(func=cmd_add)

    restore = sub.add_parser("restore", help="discard local changes, or remove files from the shelf with --staged")
    restore.add_argument("--staged", action="store_true", help="remove files from their shelf instead of touching local files")
    restore.add_argument("-n", "--dry-run", action="store_true")
    restore.add_argument("paths", nargs="+")
    restore.set_defaults(func=cmd_restore)

    diff = sub.add_parser("diff", help="diff local files against their shelf, or the shelf against the depot")
    diff.add_argument("--staged", "--cached", action="store_true", help="diff the shelf against the depot")
    diff.add_argument("paths", nargs="*")
    diff.set_defaults(func=cmd_diff)

    mv = sub.add_parser("mv", help="move opened files to another changelist")
    mv.add_argument("args", nargs="+", metavar="<path>... <CL|default>")
    mv.set_defaults(func=cmd_mv)

    new = sub.add_parser("new", help="create a pending changelist and print its number")
    new.add_argument("message")
    new.add_argument("paths", nargs="*", help="opened files to move into the new changelist")
    new.set_defaults(func=cmd_new)

    pull = sub.add_parser("pull", help="sync the workspace and list files that need resolving")
    pull.add_argument("-n", "--dry-run", action="store_true")
    pull.add_argument("paths", nargs="*")
    pull.set_defaults(func=cmd_pull)

    commit = sub.add_parser("commit", help="submit a changelist after checking everything is shelved")
    commit.add_argument("change", metavar="CL")
    commit.add_argument("-m", "--message", help="replace the changelist description")
    commit.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    commit.add_argument("-f", "--force", action="store_true", help="submit even if some local changes aren't shelved")
    commit.set_defaults(func=cmd_commit)

    log = sub.add_parser("log", help="list submitted changes")
    log.add_argument("-n", "--max-count", type=int, default=20)
    log.add_argument("--oneline", action="store_true")
    log.add_argument("paths", nargs="*")
    log.set_defaults(func=cmd_log)

    build = sub.add_parser("build", help="build the project's editor target for the current OS")
    build.add_argument("target", nargs="?", help="target to build instead of <Project>Editor")
    build.add_argument("-c", "--config", default="Development", choices=["Debug", "DebugGame", "Development", "Shipping", "Test"])
    build.add_argument("--scw", "--shader-worker", dest="shader_worker", action="store_true", help="build ShaderCompileWorker instead of the project")
    build.set_defaults(func=cmd_build)

    gen = sub.add_parser("gen", help="generate project files for the current OS")
    gen.add_argument("generator", nargs="?", default="vscode", choices=["vscode", "clangd"])
    gen.set_defaults(func=cmd_gen)

    clean = sub.add_parser("clean", help="delete the project's build output and caches")
    clean.add_argument("-n", "--dry-run", action="store_true")
    clean.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    clean.set_defaults(func=cmd_clean)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()

        return 1

    if args.command == "mv" and len(args.args) < 2:
        parser.error("mv needs at least one path and a target changelist")

    try:
        return args.func(args)
    except PitError as e:
        print(f"pit: {e}", file=sys.stderr)

        return 1
    except subprocess.CalledProcessError as e:
        print(f"pit: {(e.stderr or '').strip() or e}", file=sys.stderr)

        return 1
    except FileNotFoundError:
        print("pit: p4 not found on PATH", file=sys.stderr)

        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
