# Copyright 2026 Sandflow. Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License. You may obtain a copy of the
# License at http://www.apache.org/licenses/LICENSE-2.0. Distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#
# Adapted from Sandflow's evaluation harness (Apache-2.0): same parts/flat contracts, strict booleans, colour bounds, GLB exports and units (`run`,
# `build`, `export_*` below keep its logic line for line). Added: the static policy re-applied,
# restricted builtins, a guarded import/getattr, sand3d's own file I/O disabled, an audit hook,
# and a request/result protocol for the node's sandbox.
"""Run one Dust program in the executor environment (Python 3.13, bpy, sand3d) and export a GLB.

    python -I worker.py <work_dir>

Reads <work_dir>/request.json, writes <work_dir>/result.json and the GLB it names. The program is
untrusted: the caller runs this in a throwaway sandboxed process (see sandbox.py).
"""
import ast
import builtins
from contextlib import ExitStack, nullcontext
import json
import os
from pathlib import Path
import sys
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # -I leaves the script's directory off sys.path.

import policy  # noqa: E402  (stdlib only)

PROGRAM_NAME = "program.py"


class Refused(Exception):
    """The program asked for something outside the policy."""


# --- Runtime guard -----------------------------------------------------------------------------

SAFE_BUILTIN_NAMES = (
    "abs", "all", "any", "ascii", "bin", "bool", "bytearray", "bytes", "callable", "chr",
    "complex", "dict", "divmod", "enumerate", "filter", "float", "frozenset", "hash", "hex",
    "id", "int", "isinstance", "issubclass", "iter", "len", "list", "map", "max", "min", "next",
    "oct", "ord", "pow", "print", "range", "repr", "reversed", "round", "set", "slice", "sorted",
    "str", "sum", "tuple", "zip", "format", "object", "classmethod", "staticmethod", "property",
    "super", "NotImplemented", "Ellipsis", "None", "True", "False", "__build_class__",
)


def _module_name(obj):
    """The allowed top-level module `obj` is, for owner-specific attribute rules."""
    if isinstance(obj, type(sys)):
        name = getattr(obj, "__name__", "").split(".")[0]
        return "sand3d" if name == "sky3d" else name
    return None


def safe_getattr(obj, name, *default):
    if not isinstance(name, str):
        raise TypeError("attribute name must be a string")
    reason = policy.check_attribute(name, _module_name(obj))
    if reason is None and name in ("format", "format_map"):
        reason = f"attribute '{name}' is not available to programs"
    if reason:
        raise Refused(reason)
    return getattr(obj, name, *default)


def safe_hasattr(obj, name):
    try:
        safe_getattr(obj, name)
    except Refused:
        return False
    except AttributeError:
        return False
    return True


def safe_type(obj):
    """type(x) only: the three-argument form builds classes from dictionaries."""
    return type(obj)


def safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level:
        raise Refused("relative import is not allowed")
    top = name.split(".")[0]
    if top not in policy.ALLOWED_MODULES:
        raise Refused(f"import of '{name}' is not allowed")
    if name != top and name not in ("numpy.random", "numpy.linalg"):
        raise Refused(f"import of submodule '{name}' is not allowed")
    owner = "sand3d" if top == "sky3d" else top
    for item in fromlist or ():
        if item == "*":
            if owner not in ("sand3d", "math"):
                raise Refused(f"'from {name} import *' is not allowed")
            continue
        reason = policy.check_attribute(item, owner)
        if reason:
            raise Refused(reason)
    if top == "sky3d":  # Former module name.
        import sand3d
        return sand3d
    return __import__(name, globals, locals, fromlist, 0)


def program_builtins():
    table = {name: getattr(builtins, name) for name in SAFE_BUILTIN_NAMES}
    for name in dir(builtins):
        value = getattr(builtins, name)
        if isinstance(value, type) and issubclass(value, BaseException):
            table[name] = value
    table.update(getattr=safe_getattr, hasattr=safe_hasattr, type=safe_type, __import__=safe_import)
    return table


def _denied(name):
    def denied(*args, **kwargs):
        raise Refused(f"sand3d.{name} touches files; the node exports the object itself")
    denied.__name__ = name
    return denied


def disable_sand3d_io(sand3d):
    """Turn off sand3d's own file I/O for the program; return the real exporter for the node."""
    from sand3d import _core, assembly, profile

    real_export = sand3d.export
    for name in ("export", "fingerprint"):
        setattr(sand3d, name, _denied(name))
    assembly.export = _denied("export")
    _core.text_file = _denied("text_file")
    # `text(..., font=path)` loads a font file. Swap the implementation inside the verb wrapper so
    # the wrapper's own bookkeeping (the caller's line) is unchanged.
    original_text = profile.text

    def text(s, size, font=None):
        if font is not None:
            raise Refused("text(font=...) loads a font file; programs use Blender's own font")
        return original_text(s, size)

    closure = dict(zip(sand3d.text.__code__.co_freevars, sand3d.text.__closure__ or ()))
    if "implementation" not in closure:
        raise RuntimeError("sand3d.text is not the verb wrapper this guard expects (sand3d 1.7.0)")
    closure["implementation"].cell_contents = text
    profile.text = text
    return real_export


class AuditGuard:
    """sys.addaudithook policy: no process, network, foreign code, or file access outside the work
    directory (writes) and the interpreter's own install (reads). Catches what a policy miss would
    reach through Python; Blender's C code is not audited, which is why the OS sandbox exists."""

    DENY_PREFIXES = (
        "socket.", "ctypes.", "subprocess.", "os.exec", "os.spawn", "os.posix_spawn", "os.fork",
        "os.system", "os.startfile", "os.kill", "os.killpg", "pty.", "shutil.", "urllib.",
        "http.client.", "ftplib.", "smtplib.", "poplib.", "imaplib.", "nntplib.", "telnetlib.",
        "webbrowser.", "winreg.", "msvcrt.", "_winapi.", "mmap.", "cpython.run_", "sys.settrace",
        "sys.setprofile", "sys._current_frames", "sys.monitoring", "gc.get_", "code.__new__",
        "function.__new__", "builtins.input", "os.putenv", "os.unsetenv", "os.chdir", "os.chmod",
        "os.chown", "os.chflags", "os.lchflags", "os.setxattr", "os.removexattr", "os.link",
        "os.symlink", "os.truncate", "os.utime", "sqlite3.", "pickle.find_class",
        "sys.addaudithook", "signal.",
    )
    PATH_EVENTS = ("os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.listdir", "os.scandir",
                   "glob.glob", "glob.glob2", "os.walk")
    DENY_IMPORTS = frozenset({
        "ctypes", "_ctypes", "socket", "_socket", "subprocess", "_posixsubprocess", "multiprocessing",
        "_multiprocessing", "urllib", "http", "ssl", "_ssl", "ftplib", "smtplib", "pty", "winreg",
        "_winapi", "msvcrt", "mmap", "pickle", "_pickle", "marshal", "shutil", "tempfile", "asyncio",
        "threading", "_thread", "signal", "importlib", "zipimport", "sqlite3", "webbrowser", "code",
        "codeop", "runpy", "pdb", "bdb", "inspect", "gc",
    })

    def __init__(self, work):
        self.work = self._norm(work)
        roots = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix, str(HERE)}
        roots |= {p for p in sys.path if p and os.path.isdir(p)}
        self.read_roots = tuple(sorted({self._norm(r) for r in roots}))
        self.active = False
        self.denied = []
        self.seen = None  # set() to record every event name seen while active (diagnostics)

    @staticmethod
    def _norm(path):
        return os.path.normcase(os.path.realpath(os.fspath(path)))

    def _inside(self, path, roots):
        try:
            if isinstance(path, int):
                return True  # An already-open descriptor: nothing new is reached.
            if isinstance(path, bytes):
                path = os.fsdecode(path)
            full = self._norm(os.path.join(self.work, os.fspath(path)))
        except Exception:
            return False
        return any(full == root or full.startswith(root.rstrip(os.sep) + os.sep) for root in roots)

    def refuse(self, event, detail):
        self.denied.append(f"{event} {detail}"[:300])
        raise Refused(f"blocked at run time: {event} {detail}"[:300])

    def __call__(self, event, args):
        if not self.active:
            return
        if self.seen is not None:
            self.seen.add(event)
        if event == "open":
            path, mode, flags = (tuple(args) + (None, None, None))[:3]
            writes = (isinstance(mode, str) and any(c in mode for c in "wax+")) or (
                isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
                                                    | os.O_APPEND))
            roots = (self.work,) if writes else (self.work, *self.read_roots)
            if not self._inside(path, roots):
                self.refuse(event, f"{path!r} ({'write' if writes else 'read'})")
            return
        if event in self.PATH_EVENTS:
            paths = [a for a in args if isinstance(a, (str, bytes, os.PathLike))]
            roots = (self.work, *self.read_roots) if event in ("os.listdir", "os.scandir", "glob.glob",
                                                              "glob.glob2", "os.walk") else (self.work,)
            for path in paths:
                if not self._inside(path, roots):
                    self.refuse(event, repr(path))
            return
        if event == "import":
            top = str(args[0]).split(".")[0] if args else ""
            if top in self.DENY_IMPORTS:
                self.refuse(event, top)
            return
        if event.startswith(self.DENY_PREFIXES):
            self.refuse(event, "")


# --- Execution (evaluation harness logic) -----------------------------------------------------

def run(program, destination, soft=False, form="parts", export="materials", guard=None, export_format="glb"):
    import bpy  # noqa: F401  (imported before the guard, as the reference does at module level)
    import sand3d
    from sand3d import edit, materials
    from color_bounds import bound_rgb

    # Former module name.
    sys.modules["sky3d"] = sand3d
    sand3d._core.settled = True
    sand3d.empty_scene()
    original = edit._boolean

    def boolean(*args, **kwargs):
        strict = getattr(edit, "strict", None)
        with strict() if strict and not soft else nullcontext():
            return original(*args, **kwargs)

    edit._boolean = boolean
    real_export = disable_sand3d_io(sand3d)
    preserve_materials = export in ("materials", "sand3d")
    if preserve_materials:
        parse_color = materials._hex

        def parse_bounded_color(color, name="color"):
            return parse_color(bound_rgb(color), name)

        materials._hex = parse_bounded_color
        try:
            return build(program, destination, form, export, real_export, guard, export_format)
        finally:
            materials._hex = parse_color
    return build(program, destination, form, export, real_export, guard, export_format)


def build(program, destination, form, export, real_export, guard, export_format="glb"):
    import bpy
    import numpy as np
    import sand3d
    import trimesh

    tree = ast.parse(program, filename=PROGRAM_NAME) if isinstance(program, str) else program
    code = compile(tree, PROGRAM_NAME, "exec")
    root = None
    if guard:
        guard.active = True
    if form == "flat":
        # A flat program builds its solid as a module: what it leaves in the scene is the object.
        exec(code, {"__name__": "__main__", "__builtins__": program_builtins()})
    else:
        function = next((node for node in tree.body if isinstance(node, ast.FunctionDef)), None)
        if function is None:
            raise ValueError("A parts program defines its object in a function; this one has none "
                             "(set form to flat)")
        scope = {"__name__": "__sand3d__", "__builtins__": program_builtins()}
        exec(code, scope)
        part = scope[function.name]()
        if isinstance(part, sand3d.Handle):
            part = part.root
        if not isinstance(part, bpy.types.Object):
            raise TypeError(f"{function.name}() returned {type(part).__name__}, not a sand3d object")
        root = part
        keep = {part, *part.children_recursive}
        for obj in list(bpy.data.objects):
            if obj not in keep:
                bpy.data.objects.remove(obj, do_unlink=True)
    dest_path = Path(destination).resolve()
    fmt = (export_format or "glb").lower()
    if fmt in ("obj", "stl", "usda"):
        target_root = root
        if target_root is None:
            roots = [obj for obj in bpy.context.scene.objects if obj.parent is None]
            if not roots:
                raise ValueError("The program left no scene objects to export")
            target_root = roots[0] if len(roots) == 1 else sand3d.group(*roots, name="dust_root")
        real_export(target_root, str(dest_path))
        if not dest_path.is_file() or dest_path.stat().st_size == 0:
            raise ValueError(f"sand3d.export produced no {fmt} output")
        return {"export_format": fmt, "unit": "mm", "exporter": "sand3d"}
    if fmt != "glb":
        raise ValueError(f"Unsupported export format: {fmt!r}")
    if export == "sand3d":
        if root is None:
            raise ValueError("sand3d's exporter needs the object a parts program returns")
        real_export(root, str(Path(destination).resolve()))
        return {"glb_unit": "m", "exporter": "sand3d"}
    if export == "materials":
        from material_glb import export as export_materials
        from color_bounds import bounded_function
        from sand3d import materials

        # Resolve Sand3D color functions to linear corner attributes on their native materials.
        with ExitStack() as surfaces:
            functions = materials.FUNCTIONS.copy()
            surfaces.callback(materials.FUNCTIONS.update, functions)
            materials.FUNCTIONS.update({key: bounded_function(fn) for key, fn in functions.items()})
            for obj in bpy.context.scene.objects:
                if obj.parent is None:
                    surfaces.enter_context(materials.exporting(obj))
            details = export_materials(destination, unit_scale=.001)
            details["exporter"] = "materials"
            return details
    bpy.ops.export_scene.gltf(filepath=str(Path("native.glb").resolve()), export_format="GLB", export_apply=True)
    scene = trimesh.load_scene("native.glb", process=False)
    mesh = scene.to_mesh()
    if not len(mesh.faces):
        raise ValueError("The program left no mesh faces")
    mesh.vertices = np.asarray(mesh.vertices) * .001  # Sand3D millimetres to glTF metres.
    mesh.export(destination)
    return {"glb_unit": "m", "exporter": "geometry"}


def pin_cpus(cpus):
    """Linux: hold this process, and every thread it starts later, to the logical CPUs `cpus` (chosen by
    the parent, sandbox.pick_cpus). Blender's task scheduler (oneTBB) sizes its pool from this mask when
    bpy is imported, which happens after this; any other thread shares these CPUs. CPU time thus stays
    under len(cpus) x wall time. Elsewhere: Windows sets it in the Job Object, macOS has no affinity.
    Returns how many CPUs this process may use, or None when unknown."""
    if not hasattr(os, "sched_getaffinity"):
        return None
    if cpus:
        try:
            for task in os.listdir("/proc/self/task"):  # Only the main thread so far; all of them anyway.
                os.sched_setaffinity(int(task), cpus)
        except (OSError, ValueError):
            pass  # Left as it was: the CPU-time limit still holds, it may then come first.
    return len(os.sched_getaffinity(0))


def apply_limits(limits):
    """POSIX rlimits on this process, soft = hard so the program cannot raise them. On Windows the
    parent's Job Object holds the limits instead."""
    try:
        import resource
    except ImportError:
        return
    mb = 1024 * 1024

    def cap(kind, value):
        soft, hard = resource.getrlimit(kind)
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        try:
            resource.setrlimit(kind, (value, value))
        except (ValueError, OSError):
            pass

    cap(resource.RLIMIT_CPU, int(limits["cpu_s"]))
    cap(resource.RLIMIT_FSIZE, int(limits["file_mb"]) * mb)
    cap(resource.RLIMIT_CORE, 0)
    if sys.platform.startswith("linux"):  # Counts every mapping since Linux 4.7; macOS ignores it.
        cap(resource.RLIMIT_DATA, int(limits["memory_mb"]) * mb)


def warm_up(work):
    """Run both exporters once on a throwaway cube so the modules they import lazily (Blender's
    glTF add-on, logging.handlers, trimesh's exchange code) load before the audit guard is on.
    `run` then starts from a factory-empty scene, as the reference does."""
    import bpy
    import trimesh

    bpy.ops.wm.read_factory_settings(use_empty=True)
    bpy.ops.mesh.primitive_cube_add()
    probe = work / "warm-up.glb"
    bpy.ops.export_scene.gltf(filepath=str(probe), export_format="GLB", export_apply=True,
                              export_yup=True, export_materials="EXPORT", export_extras=True,
                              export_vertex_color="MATERIAL")
    trimesh.load_scene(str(probe), process=False).to_mesh().export(str(probe))
    probe.unlink()
    bpy.ops.wm.read_factory_settings(use_empty=True)


def main(work):
    work = Path(work).resolve()
    os.chdir(work)
    request = json.loads((work / "request.json").read_text(encoding="utf-8"))
    cpus = pin_cpus(request["limits"].get("cpus"))
    apply_limits(request["limits"])
    if request.get("wait_stdin", False):
        sys.stdin.readline()  # Optional parent handshake (Windows Job Object).
    program = (work / PROGRAM_NAME).read_text(encoding="utf-8")
    start = time.monotonic()
    row = {} if cpus is None else {"cpus": cpus}
    guard = None
    try:
        verdict = policy.check(program) if request.get("policy", True) else policy.Verdict(True)
        if not verdict:
            row = {"status": "ERR_POLICY", "error": verdict.message()}
        else:
            executable = verdict.tree if verdict.tree is not None else program
            form = request.get("form", "auto")
            if form == "auto":
                form = policy.detect_form(program)
            row["form"] = form
            # Imports the program may trigger are loaded now, while nothing is guarded.
            import bpy  # noqa: F401
            import numpy  # noqa: F401
            import trimesh  # noqa: F401
            import mathutils  # noqa: F401
            import sand3d  # noqa: F401
            import material_glb  # noqa: F401
            import color_bounds  # noqa: F401
            from sand3d import (assembly, edit, filling, frames, implicit, joints, lights,  # noqa: F401
                                materials, meshfile, profile, shade, solids, trace, tufts, urdf,
                                usd, ifcfile)
            for name in ("math", "cmath", "random", "itertools", "functools", "collections",
                         "colorsys", "statistics", "bisect", "heapq", "copy", "numpy.random",
                         "numpy.linalg"):
                __import__(name)
            warm_up(work)
            if request.get("marker"):  # Start of the program's own output: the parent hides the
                sys.stdout.flush()     # harmless start-up lines before it (STARTUP_NOISE).
                sys.stderr.flush()
                print(request["marker"], flush=True)
            if verdict.font_ignored:
                print(f"WARNING: {policy.FONT_WARNING}", flush=True)
            if request.get("audit", True):
                guard = AuditGuard(work)
                if request.get("audit_trace"):
                    guard.seen = set()
                sys.addaudithook(guard)
            details = run(executable, request.get("output", "mesh.glb"), request.get("soft", False),
                          form, request.get("export", "materials"), guard,
                          request.get("export_format", "glb"))
            row.update(status="OK", error=None, **details)
    except Refused as error:
        row.update(status="ERR_POLICY", error=str(error))
    except BaseException as error:  # noqa: BLE001  (the program's own failure is the result)
        row.update(status="ERR_EXEC", error=f"{type(error).__name__}: {error}")
    finally:
        if guard:
            guard.active = False
            if guard.denied:
                row["audit_denied"] = guard.denied[:20]
            if guard.seen is not None:
                row["audit_seen"] = sorted(guard.seen)
    row["latency_s"] = time.monotonic() - start
    (work / "result.json").write_text(json.dumps(row), encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])
