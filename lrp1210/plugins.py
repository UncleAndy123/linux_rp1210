"""Finding, loading and checking adapter layers (plugins). See docs/ADAPTER-SPEC.md."""
import importlib.util
import inspect
import os
import re
import sys

from . import adapter_api as A

BUILTIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "adapters")
LOCAL_DIR = "/usr/local/lib/rp1210d/adapters"        # drop-in folder: copy plugins here
SYSTEM_DIR = "/usr/lib/rp1210d/adapters"             # for plugins shipped in their own .deb
NAME_RE = re.compile(r"^[a-z0-9_]{1,20}$")
REQUIRED = ("open", "close", "enable_can", "send_can")
REQUIRED_J1939 = ("enable_j1939", "claim_j1939", "send_j1939")


def search_path():
    """Directories searched in order; the first plugin found with a name wins."""
    extra = [p for p in os.environ.get("RP1210D_ADAPTER_PATH", "").split(":") if p]
    return extra + [LOCAL_DIR, SYSTEM_DIR, BUILTIN_DIR]


def _candidates(directory):
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return
    for n in names:
        p = os.path.join(directory, n)
        if n.endswith(".py") and not n.startswith("_") and os.path.isfile(p):
            yield n[:-3], p
        elif os.path.isfile(os.path.join(p, "__init__.py")) and not n.startswith(("_", ".")):
            yield n, os.path.join(p, "__init__.py")


def find_all():
    """{name: path} of every plugin on the search path (first one wins)."""
    found = {}
    for d in search_path():
        for name, path in _candidates(d):
            found.setdefault(name, path)
    return found


def load_module(path, name=None):
    if name is None:
        name = os.path.basename(os.path.dirname(path)) if path.endswith("__init__.py") else \
            os.path.splitext(os.path.basename(path))[0]
    modname = f"rp1210d_adapter_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"
    spec = importlib.util.spec_from_file_location(modname, path,
                                                  submodule_search_locations=[os.path.dirname(path)]
                                                  if path.endswith("__init__.py") else None)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(modname, None)
        raise
    return mod


def check_module(mod, expect_name=None):
    """List of problems (empty = valid) with a loaded plugin module."""
    errors = []
    if getattr(mod, "API_VERSION", None) != A.API_VERSION:
        errors.append(f"API_VERSION must be {A.API_VERSION} (found {getattr(mod, 'API_VERSION', None)!r})")
    cls = getattr(mod, "ADAPTER", None)
    if not (inspect.isclass(cls) and issubclass(cls, A.AdapterBase)):
        errors.append("ADAPTER must be a class derived from lrp1210.adapter_api.AdapterBase")
        return errors
    if not isinstance(cls.NAME, str) or not NAME_RE.match(cls.NAME):
        errors.append("NAME must be 1-20 characters of a-z, 0-9, _")
    elif expect_name and cls.NAME != expect_name:
        errors.append(f"NAME {cls.NAME!r} must match the file name {expect_name!r}")
    if not isinstance(cls.DESCRIPTION, str) or not cls.DESCRIPTION.strip() or len(cls.DESCRIPTION) > 60 \
            or any(ch in cls.DESCRIPTION for ch in "\r\n;["):
        errors.append("DESCRIPTION must be one line, 1-60 characters, without ; or [")
    if not isinstance(cls.CHANNELS, int) or not 1 <= cls.CHANNELS <= 6:
        errors.append("CHANNELS must be 1..6")
    protos = tuple(cls.PROTOCOLS) if isinstance(cls.PROTOCOLS, (tuple, list)) else ()
    if A.PROTOCOL_CAN not in protos or not set(protos) <= {A.PROTOCOL_CAN, A.PROTOCOL_J1939}:
        errors.append('PROTOCOLS must contain "CAN" and may contain "J1939"')
    if not cls.SPEEDS or not all(isinstance(s, int) and 10000 <= s <= 1000000 for s in cls.SPEEDS):
        errors.append("SPEEDS must list bit rates in bit/s (10000..1000000)")
    if cls.DEVICE_ID is not None and not (isinstance(cls.DEVICE_ID, int) and 1 <= cls.DEVICE_ID <= 254):
        errors.append("DEVICE_ID must be None or 1..254")
    if not isinstance(getattr(cls, "AUTO_ENABLE", True), bool):
        errors.append("AUTO_ENABLE must be True or False")
    if not isinstance(cls.OPTIONS, dict):
        errors.append("OPTIONS must be a dict of option name -> help text")
    needed = REQUIRED + (REQUIRED_J1939 if A.PROTOCOL_J1939 in protos else ())
    for m in needed:
        if getattr(cls, m, None) is getattr(A.AdapterBase, m):
            errors.append(f"method {m}() is required")
    return errors


def mtime(path):
    """Change marker for a plugin file or package folder."""
    d = os.path.dirname(path) if path.endswith("__init__.py") else None
    try:
        if d:
            return max(os.stat(os.path.join(r, f)).st_mtime for r, _, fs in os.walk(d) for f in fs if f.endswith(".py"))
        return os.stat(path).st_mtime
    except (OSError, ValueError):
        return 0.0


def load(name, path=None):
    """The ADAPTER class of the named plugin. Raises LookupError / ValueError with a readable reason."""
    path = path or find_all().get(name)
    if not path:
        raise LookupError(f"no adapter layer named {name!r} (looked in {', '.join(search_path())})")
    mod = load_module(path, name)
    errors = check_module(mod, name)
    if errors:
        raise ValueError(f"adapter layer {name} ({path}): " + "; ".join(errors))
    cls = mod.ADAPTER
    cls.SOURCE = path
    return cls
