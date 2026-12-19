import argparse
import difflib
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

    ut = shutil.which("ut")

    if ut:
        sys.stdout.flush()
        check = subprocess.run([ut, "check"], capture_output=True, text=True, env=ut_env())

        if check.stdout:
            print()
            sys.stdout.write(check.stdout)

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


def ut_env():
    return {**os.environ, "UT_GEN_HINT": "pit gen"}


def require_ut():
    ut = shutil.which("ut")

    if ut is None:
        raise PitError("ut not found on PATH (it builds and generates Unreal projects, pit only adds the Perforce steps)")

    return ut


def cmd_gen(args):
    ut = require_ut()
    info = subprocess.run([ut, "info", "--json"], capture_output=True, text=True)

    if info.returncode != 0:
        raise PitError(info.stderr.strip() or "`ut info` failed")

    # The generator rewrites .ignore, which Perforce keeps read-only. Open it, let the generator
    # write its own, then revert so the checked-in one comes back.
    ignore_file = os.path.join(json.loads(info.stdout)["workspace"], ".ignore")
    records = p4("fstat", "-T", "headAction,action", ignore_file) if os.path.exists(ignore_file) else []
    checked_in = bool(records) and records[0].get("headAction") not in DELETE_ACTIONS

    if checked_in and records[0].get("action"):
        raise PitError(".ignore is opened in Perforce, and `pit gen` reverts it afterwards. Shelve or revert your edit first")

    if checked_in:
        p4("edit", ignore_file)

        try:
            os.remove(ignore_file)
        except OSError as e:
            p4("revert", ignore_file)

            raise PitError(f"couldn't remove {ignore_file} after `p4 edit`: {e}")

    try:
        rc = subprocess.run([ut, "gen", *args.ut_args], env=ut_env()).returncode
    finally:
        if checked_in:
            p4("revert", ignore_file)

    return rc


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

  gen [vscode|clangd]              `ut gen`, with the checked-in .ignore opened and reverted around it

Unreal builds, project files and cleaning are in `ut` (run `ut -h`).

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

    gen = sub.add_parser("gen", help="run `ut gen` with the checked-in .ignore opened and reverted around it")
    gen.add_argument("ut_args", nargs=argparse.REMAINDER, metavar="[vscode|clangd]")
    gen.set_defaults(func=cmd_gen)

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
