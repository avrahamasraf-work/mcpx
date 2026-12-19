"""Static safety policy for Dust programs: what a sand3d program may say before it runs.

A Dust program is model output, hence untrusted code. This module decides, from the program's
syntax tree alone, whether it stays inside the vocabulary Dust programs actually use, and
rejects everything that reaches outside it: imports beyond an allowlist, any name or attribute
starting with an underscore (dunders, private modules), the builtins that execute, open or
introspect, and the file, network or process entry points of sand3d, numpy and Blender objects.

It is the first of several layers: the worker re-applies it,
then runs the program with restricted builtins, a guarded import and getattr, a patched sand3d,
an audit hook, in a throwaway sandboxed process. Standard library only, Python 3.10+: it runs both
in ComfyUI's interpreter and in the executor's.
"""
from __future__ import annotations

import ast
from collections import Counter
import string
from dataclasses import dataclass, field

MAX_SOURCE_CHARS = 1_000_000   # Dust writes at most 32 768 tokens, about 150 kB.
MAX_NODES = 400_000
FONT_WARNING = "font argument ignored: Blender's built-in font used"

# Top-level modules a program may import. Measured: sand3d (and its former name sky3d), random,
# numpy, math. The rest are pure computation modules a program may plausibly use.
ALLOWED_MODULES = frozenset({
    "sand3d", "sky3d", "math", "cmath", "random", "numpy", "mathutils",
    "itertools", "functools", "collections", "colorsys", "statistics", "bisect", "heapq", "copy",
    "__future__",
})

# Names from sand3d a program may use: the public vocabulary of sand3d 1.7.0 (`sand3d.__all__`),
# minus what touches files. `export(root, path)` writes .glb/.obj/.stl/.ifc/.urdf/.usda (and with
# trace= a JSON, removing a stale one first); `fingerprint()` reads the library's own source.
# Explicit fonts on direct text calls are removed before compilation. The worker also blocks
# font loading at run time. Internal modules (`sand3d.usd`, `sand3d.meshfile`...) are not in the list.
SAND3D_PUBLIC = frozenset({
    "rect", "circle", "ellipse", "slot", "polygon", "poly", "arc", "tangent_arc", "spline",
    "superellipse", "station", "text", "offset", "stroke", "wrap", "mirror",
    "extrude", "revolve", "sweep", "loft", "body", "hull", "field", "noise", "waves", "fill", "wire",
    "helix", "spiral", "box", "cylinder", "tube", "cone", "sphere", "wedge", "torus", "dome",
    "cut", "join", "intersect", "split", "delete", "copy", "hole", "pocket", "merge", "scale",
    "fillet", "chamfer", "soften", "shell", "dent", "lay", "blend", "displace", "bend", "twist", "taper",
    "Frame", "Frames", "bbox", "local", "at", "transform", "grid", "ring", "along", "phyllotaxis",
    "branches", "vary", "scatter", "snap", "gear", "knurl", "thread", "tufts", "material", "smooth",
    "light", "joint", "pose", "seat", "group", "assembly", "attach", "Handle", "empty_scene", "units",
    "facets",
})
SAND3D_DENIED = frozenset({"export", "fingerprint"})

# Dunder attributes allowed: a name (`type(error).__name__` appears in real programs) and the
# initializer, for `super().__init__(...)` in a program's own classes. Neither leads further
# without another underscore attribute.
SAFE_DUNDER_ATTRIBUTES = frozenset({"__name__", "__init__"})

# Special methods a program's own classes may define. They run as program code (restricted
# builtins, vetted attributes) wherever they are called from; the others are refused because they
# change attribute lookup, object lifetime, class creation or pickling.
SAFE_DUNDER_DEFS = frozenset({
    "__init__", "__repr__", "__str__", "__eq__", "__ne__", "__hash__", "__lt__", "__le__", "__gt__",
    "__ge__", "__len__", "__iter__", "__next__", "__getitem__", "__contains__", "__call__",
    "__add__", "__radd__", "__sub__", "__rsub__", "__mul__", "__rmul__", "__truediv__",
    "__neg__", "__bool__", "__enter__", "__exit__", "__post_init__",
})

# numpy's file, pickle, foreign-code and network entry points (np.DataSource opens URLs).
NUMPY_DENIED = frozenset({
    "load", "loads", "save", "savez", "savez_compressed", "loadtxt", "savetxt", "genfromtxt",
    "fromfile", "tofile", "fromregex", "memmap", "DataSource", "dump", "dumps", "lib", "ctypeslib",
    "f2py", "distutils", "testing", "rec", "ma", "char", "core", "show_config", "show_runtime",
    "get_include", "info", "lookfor", "source", "who", "add_docstring", "add_newdoc", "from_dlpack",
    "frompyfunc", "vectorize", "piecewise", "apply_along_axis", "apply_over_axes", "set_printoptions",
    "printoptions", "seterrcall", "geterrcall",
})

# Attribute names refused on any object. Dust programs hold Blender objects (what sand3d verbs
# return), numpy arrays and Python values; none of the measured programs reads any of these.
DENIED_ATTRIBUTES = frozenset({
    # Python introspection that leads back to frames, code and globals.
    "gi_frame", "gi_code", "gi_yieldfrom", "cr_frame", "cr_code", "cr_await", "ag_frame", "ag_code",
    "ag_await", "f_globals", "f_locals", "f_builtins", "f_back", "f_code", "f_trace", "tb_frame",
    "tb_next", "co_code", "co_consts", "co_names", "func_globals", "mro",
    "format_map",  # str.format reaches attributes by name: `format` is checked on literals only.
    "attrgetter", "methodcaller",
    # Process, file and module plumbing, whatever object would carry it.
    "system", "popen", "spawnl", "spawnv", "execv", "execve", "open", "environ", "getenv",
    "putenv", "modules", "builtins", "import_module", "loader", "globals", "locals",
    # numpy arrays: raw memory, pickles and files.
    "ctypes", "tofile", "dump", "dumps",
    # Blender (bpy) objects, which sand3d verbs return: Python-evaluated drivers, text blocks run as
    # modules, files read or written by images, libraries, sequencer strips, caches, modifiers
    # (mesh cache, geometry-node import and bake) and node trees (script and IES nodes).
    "driver_add", "driver_remove", "drivers", "driver", "animation_data", "animation_data_create",
    "as_module", "save", "save_render", "pack", "unpack", "packed_file", "packed_files",
    "filepath", "filepath_raw", "filepath_from_user", "directory", "library", "libraries",
    "make_local", "path_resolve", "as_pointer", "rna_type", "bl_rna", "sequence_editor",
    "sequence_editor_create", "strips", "sequences", "modifiers", "node_tree", "node_groups",
    "cache_file", "point_cache", "users_scene", "handlers", "app", "ops", "context", "texts",
})

# Builtins that execute code, open files or reach into objects by name. Refused when a program
# uses them without binding the name itself; the worker does not provide them at run time anyway.
# `type` stays (`type(error).__name__` is real): the worker only gives its one-argument form.
DENIED_BUILTINS = frozenset({
    "open", "exec", "eval", "compile", "__import__", "globals", "locals", "vars", "dir", "input",
    "breakpoint", "help", "setattr", "delattr", "memoryview", "exit", "quit", "copyright",
    "credits", "license", "__build_class__", "__loader__", "__spec__", "__builtins__",
})


@dataclass
class Verdict:
    ok: bool
    errors: list[str] = field(default_factory=list)
    imports: set[str] = field(default_factory=set)
    tree: ast.Module | None = field(default=None, repr=False)
    font_ignored: bool = False

    def __bool__(self):
        return self.ok

    def message(self):
        return "\n".join(self.errors)


def _bindings(nodes):
    """Every name the program binds: assignments, parameters, defs, imports, loop targets."""
    for node in nodes:
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            yield node.id
        elif isinstance(node, ast.arg):
            yield node.arg
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                yield (alias.asname or alias.name).split(".")[0]
        elif isinstance(node, ast.ExceptHandler) and node.name:
            yield node.name
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            yield node.name
        elif isinstance(node, ast.MatchMapping) and node.rest:
            yield node.rest


def _text_imports(nodes, bindings):
    """Find direct imports whose local names are never rebound."""
    modules, verbs = set(), set()
    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name in ("sand3d", "sky3d") and bindings[name] == 1:
                    modules.add(name)
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module in ("sand3d", "sky3d"):
            for alias in node.names:
                name = alias.asname or alias.name
                if alias.name == "text" and bindings[name] == 1:
                    verbs.add(name)
    return modules, verbs


def _is_text_call(func, modules, verbs):
    if isinstance(func, ast.Name):
        return func.id in verbs
    return (isinstance(func, ast.Attribute) and func.attr == "text"
            and isinstance(func.value, ast.Name) and func.value.id in modules)


def _format_fields_safe(template):
    """True when a str.format template only names positions or keywords, never attributes."""
    try:
        for _, name, spec, _ in string.Formatter().parse(template):
            for part in (name or "", spec or ""):
                if "." in part or "[" in part or "{" in part:
                    return False
    except ValueError:
        return False
    return True


ALL_DENIED_NAMES = None


def _dynamic_name_reason(arg):
    """Why the attribute name `arg` of getattr/hasattr cannot be vetted statically, or None.
    A literal is checked whole. A concatenation or f-string must start with a literal that no
    refused name starts with (real programs: getattr(shells, 'exit_' + str(i)))."""
    global ALL_DENIED_NAMES
    if ALL_DENIED_NAMES is None:
        ALL_DENIED_NAMES = DENIED_ATTRIBUTES | SAND3D_DENIED | NUMPY_DENIED | {"format"}
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        if arg.value in ALL_DENIED_NAMES:
            return f"'{arg.value}' is not available to programs"
        return check_attribute(arg.value)
    prefix = None
    node = arg
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        node = node.left
    if isinstance(node, ast.Constant) and isinstance(node.value, str) and node is not arg:
        prefix = node.value
    elif isinstance(arg, ast.JoinedStr) and arg.values and isinstance(arg.values[0], ast.Constant):
        prefix = arg.values[0].value
    if not prefix:
        return "computed name without a literal prefix"
    if prefix.startswith("_"):
        return "name starts with an underscore"
    if any(name.startswith(prefix) for name in ALL_DENIED_NAMES):
        return f"computed name starting with '{prefix}' could reach a refused attribute"
    return None


def check_attribute(name, owner=None):
    """Why reading `owner.name` is refused, or None. `owner` is the module name when known."""
    if name in SAFE_DUNDER_ATTRIBUTES:
        return None
    if name.startswith("_"):
        return f"attribute '{name}' starts with an underscore"
    if name in DENIED_ATTRIBUTES:
        return f"attribute '{name}' is not available to programs"
    if owner == "numpy" and name in NUMPY_DENIED:
        return f"numpy.{name} reads or writes files or runs foreign code"
    if owner == "sand3d" and name in SAND3D_DENIED:
        return f"sand3d.{name} writes or reads files; the node exports the object itself"
    if owner == "sand3d" and name not in SAND3D_PUBLIC:
        return f"sand3d.{name} is not part of the sand3d vocabulary programs use"
    return None


def check(source: str) -> Verdict:
    """Vet the original syntax, then prepare the accepted tree for compilation."""
    verdict = Verdict(True)
    errors = verdict.errors
    if not isinstance(source, str):
        return Verdict(False, ["program is not text"])
    if len(source) > MAX_SOURCE_CHARS:
        return Verdict(False, [f"program is longer than {MAX_SOURCE_CHARS} characters"])
    if "\x00" in source:
        return Verdict(False, ["program contains a NUL byte"])
    try:
        tree = ast.parse(source, filename="program.py", mode="exec")
    except SyntaxError as error:
        return Verdict(False, [f"syntax error line {error.lineno}: {error.msg}"])
    except (ValueError, MemoryError, RecursionError) as error:
        return Verdict(False, [f"program cannot be parsed: {type(error).__name__}"])

    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        return Verdict(False, [f"program has more than {MAX_NODES} syntax nodes"])

    bound = Counter(_bindings(nodes))
    text_modules, text_verbs = _text_imports(nodes, bound)
    font_calls = []
    called = {id(node.func) for node in nodes if isinstance(node, ast.Call)}
    modules = {}  # local alias -> top-level module it names

    def refuse(node, text):
        errors.append(f"line {getattr(node, 'lineno', '?')}: {text}")

    for node in nodes:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".")[0]
                verdict.imports.add(top)
                if top not in ALLOWED_MODULES:
                    refuse(node, f"import of '{alias.name}' is not allowed")
                elif "." in alias.name and not (top == "numpy" and alias.name in ("numpy.random", "numpy.linalg")):
                    refuse(node, f"import of submodule '{alias.name}' is not allowed")
                else:
                    modules[(alias.asname or alias.name).split(".")[0]] = top
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            top = module.split(".")[0]
            verdict.imports.add(top)
            if node.level:
                refuse(node, "relative import is not allowed")
            elif top not in ALLOWED_MODULES:
                refuse(node, f"import from '{module}' is not allowed")
            elif module != top and module not in ("numpy.random", "numpy.linalg"):
                refuse(node, f"import from submodule '{module}' is not allowed")
            for alias in node.names:
                if alias.name == "*":
                    refuse(node, f"'from {module} import *' is not allowed; import names explicitly")
                    continue
                reason = check_attribute(alias.name, "sand3d" if top == "sky3d" else top)
                if reason:
                    refuse(node, reason)
        elif isinstance(node, ast.Attribute):
            owner = None
            if isinstance(node.value, ast.Name) and node.value.id in modules:
                owner = modules[node.value.id]
                owner = "sand3d" if owner == "sky3d" else owner
            if (node.attr == "format" and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)):
                if not _format_fields_safe(node.value.value):
                    refuse(node, "str.format template reaches attributes or items")
                continue
            if node.attr == "format":
                refuse(node, "str.format on a computed template is not allowed; use an f-string")
                continue
            reason = check_attribute(node.attr, owner)
            if reason:
                refuse(node, reason)
        elif isinstance(node, ast.Name):
            if (node.id in ("getattr", "hasattr", "type") and node.id not in bound
                    and id(node) not in called):
                refuse(node, f"'{node.id}' may only be called directly")
            if node.id.startswith("__"):
                refuse(node, f"name '{node.id}' is not available to programs")
            elif node.id in DENIED_BUILTINS and node.id not in bound:
                refuse(node, f"builtin '{node.id}' is not available to programs")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__") and not (
                    node.name in SAFE_DUNDER_DEFS and isinstance(node, ast.FunctionDef)):
                refuse(node, f"definition '{node.name}' is not allowed")
            if isinstance(node, ast.AsyncFunctionDef):
                refuse(node, "async functions are not allowed")
        elif isinstance(node, ast.arg) and node.arg.startswith("__"):
            refuse(node, f"parameter '{node.arg}' is not allowed")
        elif isinstance(node, ast.keyword) and node.arg and node.arg.startswith("__"):
            refuse(node, f"keyword '{node.arg}' is not allowed")
        elif isinstance(node, ast.MatchClass):
            for name in node.kwd_attrs:
                reason = check_attribute(name)
                if reason:
                    refuse(node, f"match pattern: {reason}")
        elif isinstance(node, (ast.Await, ast.AsyncFor, ast.AsyncWith)):
            refuse(node, "async code is not allowed")
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            for name in node.names:
                if name.startswith("__"):
                    refuse(node, f"name '{name}' is not allowed")
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name) and func.id in ("getattr", "hasattr") and func.id not in bound:
                reason = _dynamic_name_reason(node.args[1] if len(node.args) > 1 else None)
                if reason or len(node.args) not in ((2, 3) if func.id == "getattr" else (2,)) or node.keywords:
                    refuse(node, f"{func.id}() needs a literal attribute name ({reason or 'bad arguments'})")
            if isinstance(func, ast.Name) and func.id == "type" and "type" not in bound and (
                    len(node.args) != 1 or node.keywords):
                refuse(node, "type() takes one argument here; it does not build classes")
            fonts = [kw for kw in node.keywords if kw.arg == "font"]
            positional_font = isinstance(func, ast.Attribute) and func.attr == "text" and len(node.args) >= 3
            if _is_text_call(func, text_modules, text_verbs):
                positional_font = len(node.args) >= 3
                # Ambiguous argument lists can still be stopped by the runtime guard.
                if (len(node.args) <= 3 and len(fonts) + positional_font == 1
                        and not any(isinstance(arg, ast.Starred) for arg in node.args)
                        and all(kw.arg is not None for kw in node.keywords)):
                    font_calls.append((node, positional_font))
                    continue
            if fonts:
                refuse(node, "font= loads a font file; programs use Blender's own font")
            if positional_font:
                refuse(node, "text(..., font) loads a font file; programs use Blender's own font")

    verdict.ok = not errors
    if verdict.ok:
        # Vet even the discarded expressions so they cannot hide an otherwise refused construct.
        for call, positional in font_calls:
            if positional:
                del call.args[2]
            else:
                call.keywords = [kw for kw in call.keywords if kw.arg != "font"]
        verdict.tree = tree
        verdict.font_ignored = bool(font_calls)
    return verdict


def detect_form(source: str) -> str:
    """'parts' when the program defines its object in a function and builds nothing at module
    level, 'flat' when module-level code calls sand3d. The header form, when known, wins."""
    tree = ast.parse(source)
    defs = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
    sand3d_names = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            sand3d_names |= {(a.asname or a.name).split(".")[0] for a in node.names
                             if a.name.split(".")[0] in ("sand3d", "sky3d")}
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in ("sand3d", "sky3d"):
            sand3d_names |= {a.asname or a.name for a in node.names}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom)):
            continue
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call):
                func = sub.func
                while isinstance(func, ast.Attribute):
                    func = func.value
                if isinstance(func, ast.Name) and (func.id in sand3d_names
                                                   or func.id in {d.name for d in defs}):
                    return "flat"
    return "parts" if defs else "flat"
