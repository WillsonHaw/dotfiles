import argparse
import configparser
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys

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


def rel(path):
    try:
        return os.path.relpath(path)
    except ValueError:
        return path


def confirm(prompt):
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def gen_hint():
    return os.environ.get("UT_GEN_HINT", "ut gen")


class UtError(Exception):
    pass


class UnrealProject:
    def __init__(self, uproject, engine_root):
        self.uproject = uproject
        self.engine_root = engine_root
        self.name = os.path.splitext(os.path.basename(uproject))[0]
        self.project_dir = os.path.dirname(uproject)
        self.association = engine_association(uproject)
        self.platform = "Win64" if IS_WINDOWS else "Linux"
        # A project inside a source tree is generated with the engine, into the engine's UE5 workspace
        self.native = is_within(self.project_dir, engine_root) and os.path.exists(self.root_generator())
        self.workspace_dir = engine_root if self.native else self.project_dir
        self.workspace_name = "UE5" if self.native else self.name
        self.vscode_dir = os.path.join(self.workspace_dir, ".vscode")
        self.platform_vscode_dir = os.path.join(self.vscode_dir, self.platform)
        self.manifest_file = os.path.join(self.platform_vscode_dir, "manifest.json")
        # Outside platform_vscode_dir, which `ut gen` deletes, so clangd's background index survives a regenerate
        self.clangd_dir = os.path.join(self.vscode_dir, "clangd", self.platform)

    def editor_target(self):
        targets = sorted(glob.glob(os.path.join(self.project_dir, "Source", "*Editor.Target.cs")))
        names = [os.path.basename(t)[: -len(".Target.cs")] for t in targets]
        preferred = [n for n in names if n.lower() == f"{self.name}Editor".lower()]

        if len(preferred) == 1:
            return preferred[0]

        if len(names) == 1:
            return names[0]

        if not names:
            raise UtError(f"no *Editor.Target.cs in {rel(os.path.join(self.project_dir, 'Source'))}")

        raise UtError(f"more than one editor target ({', '.join(names)}), pass the one to build")

    def root_generator(self):
        return os.path.join(self.engine_root, "GenerateProjectFiles.bat" if IS_WINDOWS else "GenerateProjectFiles.sh")

    def editor_binary(self):
        if IS_WINDOWS:
            return os.path.join(self.engine_root, "Engine", "Binaries", "Win64", "UnrealEditor.exe")

        return os.path.join(self.engine_root, "Engine", "Binaries", "Linux", "UnrealEditor")

    def batch_file(self, name):
        if IS_WINDOWS:
            return os.path.join(self.engine_root, "Engine", "Build", "BatchFiles", f"{name}.bat")

        return os.path.join(self.engine_root, "Engine", "Build", "BatchFiles", "Linux", f"{name}.sh")

    def script_command(self, path, *args):
        if IS_WINDOWS:
            return ["cmd", "/c", path, *args]

        return ["bash", path, *args]

    def generate_command(self):
        if self.native:
            return self.script_command(self.root_generator(), "-vscode")

        return self.script_command(self.batch_file("Build"), "-projectfiles", f"-project={self.uproject}", "-game", "-vscode")


def is_within(path, root):
    path = os.path.normcase(os.path.abspath(path))
    root = os.path.normcase(os.path.abspath(root))

    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def is_engine_root(path):
    return os.path.isdir(os.path.join(path, "Engine", "Build", "BatchFiles"))


def engine_association(uproject):
    try:
        with open(uproject, encoding="utf-8-sig") as fh:
            return json.load(fh).get("EngineAssociation", "")
    except (OSError, ValueError):
        return ""


def ancestor_engine_root(path):
    current = os.path.abspath(path)

    while True:
        if is_engine_root(current):
            return current

        parent = os.path.dirname(current)

        if parent == current:
            return None

        current = parent


def registered_engines():
    engines = []

    if not IS_WINDOWS:
        install_ini = os.path.expanduser("~/.config/Epic/UnrealEngine/Install.ini")
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.optionxform = str

        try:
            parser.read(install_ini, encoding="utf-8")
        except configparser.Error:
            return engines

        if parser.has_section("Installations"):
            engines += parser.items("Installations")

        return engines

    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Epic Games\Unreal Engine\Builds") as key:
            index = 0

            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, index)
                except OSError:
                    break

                engines.append((name, value))
                index += 1
    except OSError:
        pass

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\EpicGames\Unreal Engine") as key:
            index = 0

            while True:
                try:
                    version = winreg.EnumKey(key, index)
                except OSError:
                    break

                index += 1

                try:
                    with winreg.OpenKey(key, version) as version_key:
                        engines.append((version, winreg.QueryValueEx(version_key, "InstalledDirectory")[0]))
                except OSError:
                    pass
    except OSError:
        pass

    return engines


def default_install_dirs(association):
    if not re.fullmatch(r"\d+\.\d+", association):
        return []

    folder = f"UE_{association}"

    if IS_WINDOWS:
        program_files = os.environ.get("ProgramFiles", r"C:\Program Files")

        return [os.path.join(program_files, "Epic Games", folder), os.path.expanduser(os.path.join("~", "Epic Games", folder))]

    return [os.path.expanduser(os.path.join("~", "UnrealEngine", folder)), os.path.expanduser(os.path.join("~", "Epic Games", folder))]


def resolve_engine(uproject):
    override = os.environ.get("UT_ENGINE_ROOT")

    if override:
        if not is_engine_root(override):
            raise UtError(f"UT_ENGINE_ROOT={override} has no Engine/Build/BatchFiles")

        return os.path.abspath(override)

    root = ancestor_engine_root(os.path.dirname(uproject))

    if root:
        return root

    association = engine_association(uproject)
    candidates = [path for name, path in registered_engines() if name.lower() == association.lower()]
    candidates += default_install_dirs(association)

    for candidate in candidates:
        if is_engine_root(candidate):
            return os.path.normpath(candidate)

    name = os.path.basename(uproject)
    tried = "".join(f"\n\t{os.path.normpath(c)}" for c in dict.fromkeys(candidates))

    if not tried:
        raise UtError(f"can't find engine '{association}' for {name}, set UT_ENGINE_ROOT")

    raise UtError(f"can't find engine '{association}' for {name}, set UT_ENGINE_ROOT. Tried:{tried}")


def child_uprojects(path):
    uprojects = sorted(glob.glob(os.path.join(path, "*", "*.uproject")))

    return [p for p in uprojects if os.path.basename(os.path.dirname(p)) != "Engine"]


def pick_one(uprojects, where):
    if len(uprojects) > 1:
        names = ", ".join(os.path.relpath(p, where) for p in uprojects)

        raise UtError(f"found more than one .uproject in {where}: {names}")

    return uprojects[0] if uprojects else None


def find_uproject(start):
    start = os.path.abspath(start)
    current = start

    while True:
        uproject = pick_one(sorted(glob.glob(os.path.join(current, "*.uproject"))), current)

        if uproject:
            return uproject

        if current == start or is_engine_root(current):
            uproject = pick_one(child_uprojects(current), current)

            if uproject or is_engine_root(current):
                return uproject

        parent = os.path.dirname(current)

        if parent == current:
            return None

        current = parent


def find_unreal_project():
    uproject = find_uproject(os.getcwd())

    if uproject is None:
        return None

    return UnrealProject(uproject, resolve_engine(uproject))


def require_unreal_project():
    project = find_unreal_project()

    if project is None:
        raise UtError("no .uproject here, in a parent folder or in a folder directly below this one")

    return project


def linux_sdk_version(project):
    sdk_file = os.path.join(project.engine_root, "Engine", "Config", "Linux", "Linux_SDK.json")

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

    link = os.path.join(project.engine_root, "Engine", "Extras", "ThirdPartyNotUE", "SDKs", "HostLinux", "Linux_x64", version)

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

    toolchains = os.environ.get("UT_TOOLCHAINS_DIR", os.path.expanduser("~/libs/toolchains"))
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
            relative = os.path.relpath(path, project.workspace_dir).replace(os.sep, "/")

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
    print(paint("33", f"VS Code project files are out of date ({len(changes)} change(s) since `{gen_hint()}`):"))

    for change in changes[:MAX_LISTED_CHANGES]:
        print(paint("33", f"\t{change}"))

    if len(changes) > MAX_LISTED_CHANGES:
        print(paint("33", f"\t...and {len(changes) - MAX_LISTED_CHANGES} more"))

    print(paint("33", f"run `{gen_hint()}` to regenerate them"))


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
    workspace_file = os.path.join(project.workspace_dir, f"{project.workspace_name}.code-workspace")
    properties_file = os.path.join(project.vscode_dir, "c_cpp_properties.json")

    if not os.path.exists(workspace_file) or not os.path.exists(properties_file):
        raise UtError(f"the generator did not write {rel(workspace_file)} and {rel(properties_file)}")

    def insert_platform(match):
        return f"{match.group(1)}{match.group(2)}{project.platform}{match.group(2)}{match.group(3)}"

    with open(properties_file, encoding="utf-8") as fh:
        properties = json.load(fh)

    default_config = next((c for c in properties["configurations"] if c.get("name") in DEFAULT_CPP_CONFIG_NAMES), None)

    if default_config is None:
        raise UtError(f"no default configuration found in {rel(properties_file)}")

    if "compileCommands" not in default_config:
        raise UtError("the generator wrote no IntelliSense data, check UnrealBuildTool's Log_GPF.txt (on Linux UBT needs the toolchain under Engine/Extras/ThirdPartyNotUE/SDKs)")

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
    output_file = os.path.join(project.workspace_dir, f"{project.workspace_name}-{project.platform}.code-workspace")

    with open(output_file, "w", encoding="utf-8") as fh:
        json.dump(workspace, fh, indent="\t")

    os.remove(workspace_file)
    os.remove(properties_file)

    with open(project.manifest_file, "w", encoding="utf-8") as fh:
        json.dump(build_manifest(project), fh, indent="\t")

    return output_file


def cmd_info(args):
    project = require_unreal_project()
    info = {
        "project": project.uproject,
        "engine": project.engine_root,
        "association": project.association,
        "native": project.native,
        "workspace": project.workspace_dir,
    }

    if args.json:
        print(json.dumps(info))

        return 0

    print(f"project    {project.uproject}")
    print(f"engine     {project.engine_root}" + (f" ({project.association})" if project.association else ""))
    print(f"workspace  {project.workspace_dir}" + (" (engine source tree)" if project.native else ""))

    changes = project_file_changes(project)

    if changes:
        print()
        print_project_file_changes(changes)

    return 0


def cmd_check(args):
    try:
        project = find_unreal_project()
    except UtError:
        return 0

    changes = project_file_changes(project) if project else None

    if changes:
        print_project_file_changes(changes)

    return 0


def cmd_build(args):
    project = require_unreal_project()

    if args.shader_worker:
        command = ["ShaderCompileWorker", project.platform, args.config]
    else:
        command = [args.target or project.editor_target(), project.platform, args.config, f"-Project={project.uproject}"]
        changes = project_file_changes(project)

        if changes:
            print_project_file_changes(changes)
            print()

    print(paint("1", f"building {command[0]} {project.platform} {args.config}"), file=sys.stderr)

    return subprocess.run(project.script_command(project.batch_file("Build"), *command), env=unreal_env(project)).returncode


def cmd_gen(args):
    project = require_unreal_project()
    ignore_file = os.path.join(project.workspace_dir, ".ignore")

    if os.path.exists(ignore_file) and not os.access(ignore_file, os.W_OK):
        raise UtError(f"{rel(ignore_file)} is read-only and the generator overwrites it. Make it writable (in a Perforce workspace, use `pit gen`)")

    env = unreal_env(project)
    link_in_tree_toolchain(project, env)

    if subprocess.run(project.generate_command(), env=env).returncode != 0:
        raise UtError("project file generation failed")

    output_file = split_vscode_files(project)
    print(f"wrote {rel(output_file)} and {rel(project.platform_vscode_dir)}")

    if args.generator == "clangd":
        database_dir = generate_clang_database(project, env)
        use_clangd(output_file, database_dir)
        print(f"wrote {rel(os.path.join(database_dir, 'compile_commands.json'))} and switched the workspace to clangd")

    return 0


def generate_clang_database(project, env):
    database_dir = project.clangd_dir
    os.makedirs(database_dir, exist_ok=True)
    project_glob = project.project_dir.replace(os.sep, "/") + "/..."
    command = project.script_command(
        project.batch_file("Build"),
        "-mode=GenerateClangDatabase",
        f"-Project={project.uproject}",
        project.editor_target(),
        project.platform,
        "Development",
        f"-Include={project_glob}",
        f"-OutputDir={database_dir}",
    )

    if subprocess.run(command, env=env).returncode != 0:
        raise UtError("clang database generation failed")

    return database_dir


def use_clangd(workspace_file, database_dir):
    with open(os.path.join(database_dir, "compile_commands.json"), encoding="utf-8") as fh:
        entries = json.load(fh)

    if not entries:
        raise UtError("the clang database is empty, check that the -Include filter matches the project's source files")

    with open(workspace_file, encoding="utf-8") as fh:
        workspace = json.load(fh)

    settings = workspace["settings"]

    for key in [k for k in settings if k.startswith("C_Cpp.default.")]:
        del settings[key]

    first = entries[0]
    compiler = os.path.normpath(first["arguments"][0] if "arguments" in first else shlex.split(first["command"], posix=not IS_WINDOWS)[0].strip('"'))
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


def cmd_dev(args):
    project = require_unreal_project()
    editor = project.editor_binary()

    if not os.path.exists(editor):
        raise UtError(f"{editor} doesn't exist, build the engine first (`ut build`)")

    # Detached so the editor outlives the terminal and doesn't write its log into it
    if IS_WINDOWS:
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen([editor, project.uproject, *args.editor_args], creationflags=flags, close_fds=True)
    else:
        subprocess.Popen(
            [editor, project.uproject, *args.editor_args],
            env=unreal_env(project),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    print(f"opening {rel(project.uproject)} in {rel(editor)}")

    return 0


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
  info [--json]                    show the project, its engine and the workspace `gen` writes
  dev [editor args...]             open the project in the editor
  build [target] [-c config]       build the project's editor target, or the given target
  build --scw [-c config]          build ShaderCompileWorker only
  gen [vscode|clangd]              generate VS Code project files for this OS (clangd: IntelliSense from clangd, not cpptools)
  clean [-n] [-y]                  delete Binaries, Intermediate, Saved, DerivedDataCache
  check                            say whether the VS Code project files are out of date (silent otherwise)

The project is the .uproject in the current folder, the nearest parent folder, or a folder directly
below the current one. Its engine is the source tree it sits in, else its EngineAssociation (a
registered engine, or a version installed in the default folder). UT_ENGINE_ROOT overrides it.

run `ut <command> -h` for details
"""


def build_parser():
    parser = argparse.ArgumentParser(
        prog="ut",
        description="Unreal Engine project helpers",
        epilog=COMMANDS,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        usage="ut <command> [options]",
    )
    sub = parser.add_subparsers(dest="command", metavar="<command>", help=argparse.SUPPRESS)

    info = sub.add_parser("info", help="show the project, its engine and the workspace `gen` writes")
    info.add_argument("--json", action="store_true")
    info.set_defaults(func=cmd_info)

    build = sub.add_parser("build", help="build the project's editor target for the current OS")
    build.add_argument("target", nargs="?", help="target to build instead of the editor target")
    build.add_argument("-c", "--config", default="Development", choices=["Debug", "DebugGame", "Development", "Shipping", "Test"])
    build.add_argument("--scw", "--shader-worker", dest="shader_worker", action="store_true", help="build ShaderCompileWorker instead of the project")
    build.set_defaults(func=cmd_build)

    gen = sub.add_parser("gen", help="generate project files for the current OS")
    gen.add_argument("generator", nargs="?", default="vscode", choices=["vscode", "clangd"])
    gen.set_defaults(func=cmd_gen)

    dev = sub.add_parser("dev", help="open the project in the editor")
    dev.add_argument("editor_args", nargs=argparse.REMAINDER, metavar="editor args", help="passed to the editor, e.g. -log")
    dev.set_defaults(func=cmd_dev)

    clean = sub.add_parser("clean", help="delete the project's build output and caches")
    clean.add_argument("-n", "--dry-run", action="store_true")
    clean.add_argument("-y", "--yes", action="store_true", help="skip the confirmation prompt")
    clean.set_defaults(func=cmd_clean)

    check = sub.add_parser("check", help="say whether the VS Code project files are out of date")
    check.set_defaults(func=cmd_check)

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()

        return 1

    try:
        return args.func(args)
    except UtError as e:
        print(f"ut: {e}", file=sys.stderr)

        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
