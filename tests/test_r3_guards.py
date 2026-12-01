"""Guards for teknium's round 3 findings: the decision key never follows a redirect; the plugin loaded for two
Hermes homes in one process runs as two independent copies and never touches sys.path."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
import unittest.mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "runtime"))
import ea_decide  # noqa: E402


class RedirectTests(unittest.TestCase):
    def test_key_never_follows_a_redirect(self):
        seen = []

        class Other(BaseHTTPRequestHandler):
            def do_POST(self):
                seen.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            do_GET = do_POST

            def log_message(self, *a):
                pass

        other = ThreadingHTTPServer(("127.0.0.1", 0), Other)
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        for code in (301, 302, 303, 307, 308):
            class First(BaseHTTPRequestHandler):
                def do_POST(self, code=code):
                    self.rfile.read(int(self.headers["Content-Length"]))
                    self.send_response(code)
                    self.send_header("Location", f"http://localhost:{other.server_port}/x")   # another host
                    self.end_headers()

                def log_message(self, *a):
                    pass

            first = ThreadingHTTPServer(("127.0.0.1", 0), First)
            threading.Thread(target=first.serve_forever, daemon=True).start()
            self.addCleanup(first.server_close)
            self.addCleanup(first.shutdown)
            with unittest.mock.patch.object(ea_decide, "URL", f"http://127.0.0.1:{first.server_port}/v1/decisions"), \
                    unittest.mock.patch.object(ea_decide, "_log"):
                self.assertIsNone(ea_decide.decide("x", [{"q": 1}], key="sk-test"), code)   # fails open
            self.assertEqual(seen, [], code)


CHILD = textwrap.dedent("""
    import contextvars, importlib, importlib.util, json, sys, types
    from pathlib import Path
    plugin, homes = Path(sys.argv[1]), [Path(h) for h in sys.argv[2:]]
    HOME = contextvars.ContextVar("home")           # Hermes keeps the active home in a ContextVar
    hc = types.ModuleType("hermes_constants"); hc.get_hermes_home = lambda: HOME.get(); sys.modules["hermes_constants"] = hc
    sys.modules["gateway.run"] = types.ModuleType("gateway.run")
    ns = types.ModuleType("hermes_plugins"); ns.__path__ = []; sys.modules["hermes_plugins"] = ns
    path0, out = list(sys.path), []
    scope = types.ModuleType("agent.secret_scope"); scope.get_secret = lambda n, default=None: "pw"
    sys.modules["agent"] = types.ModuleType("agent"); sys.modules["agent.secret_scope"] = scope
    class Ctx:                                      # register_* are no-ops here
        def __getattr__(self, attr): return lambda *a, **k: None
        def get_config(self, key): return {"mail_1_address": "me@example.invalid", "mail_1_host": "127.0.0.1",
                                           "mail_1_port": "1"}.get(key)
    for i, home in enumerate(homes):                # what hermes_cli/plugins_loader.py _load_directory_module does
        name = "hermes_plugins.proactive_hermes" + ("" if i == 0 else f"__home_{i}")
        HOME.set(home)
        spec = importlib.util.spec_from_file_location(name, plugin / "__init__.py", submodule_search_locations=[str(plugin)])
        mod = importlib.util.module_from_spec(spec); sys.modules[name] = mod; spec.loader.exec_module(mod)
        mod.register(Ctx())                         # the real entry path: cli import, hook, mail push start
        for _ in range(5):
            mod._offer_setup(platform="telegram")
        mi = sys.modules.get(name + ".runtime.mail_idle")
        out.append({"started": bool(mi and mi._SERVICE), "tz": mi and mi.phconf.CFG["timezone"],
                    "logger": mi and mi.log.name, "phconf": mi and id(mi.phconf)})
    for m in [m for n, m in list(sys.modules.items()) if n.endswith("mail_idle")]:
        m.stop_service()
    local = {p.stem for p in (plugin / "runtime").glob("*.py")} | {"cli", "jobs"}
    print(json.dumps({"loads": out, "flat": sorted(local & set(sys.modules)), "path_same": sys.path == path0}))
""")


class TwoHomesTests(unittest.TestCase):
    def test_two_homes_in_one_process_get_their_own_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            homes = []
            for name, tz in (("a", "Europe/Helsinki"), ("b", "America/Santiago")):
                data = Path(tmp) / name / "plugin-data" / "proactive-hermes"
                data.mkdir(parents=True)
                (data / "config.json").write_text(json.dumps({"timezone": tz}))
                (data / "jobs.json").write_text(json.dumps({"mail_radar": "0123456789ab"}))
                homes.append(str(Path(tmp) / name))
            env = {k: v for k, v in os.environ.items() if k != "HERMES_HOME"}
            proc = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), *homes], capture_output=True, text=True,
                                  timeout=60, env=env, cwd=tmp)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            res = json.loads(proc.stdout.strip().splitlines()[-1])
        a, b = res["loads"]
        self.assertEqual((a["started"], b["started"]), (True, True))
        self.assertEqual((a["tz"], b["tz"]), ("Europe/Helsinki", "America/Santiago"))
        self.assertNotEqual(a["logger"], b["logger"])
        self.assertNotEqual(a["phconf"], b["phconf"])
        self.assertEqual(res["flat"], [])          # no runtime module under a top-level name
        self.assertTrue(res["path_same"])          # sys.path untouched, also after the per-turn hook


class SlashCommandTests(unittest.TestCase):
    def test_slash_command_is_desk_and_its_text_is_user_facing(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ph_slash_test", ROOT / "__init__.py",
                                                      submodule_search_locations=[str(ROOT)])   # as Hermes loads it
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        self.addCleanup(lambda: [sys.modules.pop(n) for n in list(sys.modules) if n.split(".")[0] == "ph_slash_test"])
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)

        class Ctx:
            def __init__(self):
                self.commands = {}

            def register_command(self, name, handler, **kw):
                self.commands[name] = handler

            def __getattr__(self, attr):                    # other register_* calls are no-ops
                return lambda *a, **k: None

        ctx = Ctx()
        with unittest.mock.patch.object(mod, "_start_mail_push"):
            mod.register(ctx)
        self.assertEqual(list(ctx.commands), ["desk"])      # /proactive is a built-in alias of /loop in Hermes
        slash = ctx.commands["desk"]
        self.assertIn("set up my proactive desk", slash("setup"))
        self.assertFalse(slash("").startswith("Load"))      # the reply goes to the user, not to the model
        self.assertEqual(slash("nonsense"), "Usage: /desk [setup|status]")


# Static scan. Allowed sys.path edits: files Hermes never imports (scripts only), flat-mode branches (`else` of
# `if __package__:`) and the guarded
# "make Hermes importable" helpers, which are no-ops inside Hermes.
SYS_PATH_OK = {("runtime/phconf.py", "_get_secret"), ("runtime/desk_say.py", "_agent_path"),
               ("runtime/ph_doctor.py", "_agent_path"), ("jobs.py", "_plugin_api"), ("runtime/ea_reminders.py", "bridge"),
               ("runtime/ea_calendar_block.py", "service")}


def _plugin_files():
    return [ROOT / "__init__.py", ROOT / "cli.py", ROOT / "jobs.py", *sorted((ROOT / "runtime").glob("*.py"))]


def _walk(tree):
    """(node, enclosing function name, inside the flat-mode else branch)."""
    def visit(node, fn, flat):
        for child in ast.iter_child_nodes(node):
            f = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
            if isinstance(child, ast.If) and isinstance(child.test, ast.Name) and child.test.id == "__package__":
                for n in child.body:
                    yield n, f, flat
                    yield from visit(n, f, flat)
                for n in child.orelse:
                    yield n, f, True
                    yield from visit(n, f, True)
                continue
            yield child, f, flat
            yield from visit(child, f, flat)
    yield from visit(tree, None, False)


class StaticGuards(unittest.TestCase):
    def test_no_urlopen_and_no_sys_path_edits(self):
        bad = []
        for path in _plugin_files():
            rel = str(path.relative_to(ROOT))
            for node, fn, flat in _walk(ast.parse(path.read_text())):
                if isinstance(node, ast.Attribute) and node.attr == "urlopen":
                    bad.append(f"{rel}:{node.lineno} urlopen (follows redirects with the key)")
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr in ("insert", "append", "extend")
                        and ast.unparse(node.func.value) == "sys.path" and not flat and (rel, fn) not in SYS_PATH_OK
                        and not StaticGuards._script_only(rel)):
                    bad.append(f"{rel}:{node.lineno} sys.path.{node.func.attr} in {fn}")
        self.assertEqual(bad, [])

    def test_package_code_imports_siblings_relatively(self):
        """Everything Hermes can reach through the package imports its siblings relatively (one copy per profile)."""
        local = {p.stem for p in (ROOT / "runtime").glob("*.py")} | {"cli", "jobs"}
        bad = []
        for path in _plugin_files():
            rel = str(path.relative_to(ROOT))
            for node, fn, flat in _walk(ast.parse(path.read_text())):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import) else
                         [node.module] if isinstance(node, ast.ImportFrom) and not node.level else [])
                for name in names:
                    if name in local and not flat and not self._script_only(rel):
                        bad.append(f"{rel}:{node.lineno} flat import {name}")
        self.assertEqual(bad, [])

    @staticmethod
    def _script_only(rel):
        """Files Hermes never imports through the package: reached by no relative import or phconf.sibling call."""
        reach, todo = set(), ["__init__.py"]
        while todo:
            rel_ = todo.pop()
            if rel_ in reach:
                continue
            reach.add(rel_)
            for node in ast.walk(ast.parse((ROOT / rel_).read_text())):
                if isinstance(node, ast.ImportFrom) and node.level:
                    base = "runtime/" if node.module == "runtime" or rel_.startswith("runtime/") else ""
                    todo += [f"{base}{a.name}.py" for a in node.names if (ROOT / f"{base}{a.name}.py").exists()]
                elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "sibling"
                      and node.args and isinstance(node.args[0], ast.Constant)):
                    todo.append(f"runtime/{node.args[0].value}.py")
        return rel not in reach


class ScriptMode(unittest.TestCase):
    def test_every_file_imports_as_a_script_under_safe_path(self):
        """Cron runs these as scripts. Under PYTHONSAFEPATH (python -P) the script folder is not on sys.path,
        so each flat-mode branch has to put it there itself."""
        code = ("import importlib.util, sys\n"
                "spec = importlib.util.spec_from_file_location('probe', sys.argv[1])\n"
                "mod = sys.modules['probe'] = importlib.util.module_from_spec(spec)\n"
                "spec.loader.exec_module(mod)\n")
        bad = []
        for path in _plugin_files()[1:]:            # __init__.py is only ever a package
            res = subprocess.run([sys.executable, "-P", "-c", code, str(path)], cwd=tempfile.gettempdir(),
                                 capture_output=True, text=True, timeout=60)
            if res.returncode:
                bad.append(f"{path.relative_to(ROOT)}: {(res.stderr.strip().splitlines() or [''])[-1]}")
        self.assertEqual(bad, [], "\n".join(bad))


if __name__ == "__main__":
    unittest.main()
