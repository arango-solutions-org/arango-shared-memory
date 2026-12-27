"""install.py's order on a brand-new database: setup_schema.py, then migrate.py.

SCHEMAS names pattern_supersedes, an edge collection that only migrate.py m002
creates (with the graph). setup_schema.py used to call ensure_schema on it
anyway, and properties() on a collection that does not exist raises, so a fresh
install stopped at "setup_schema.py failed". This runs both scripts' main()
against an in-memory stand-in for a new database, with no driver and no server,
so CI exercises the install order rather than grepping for names.
"""

import contextlib
import importlib.util
import io
import os
import sys
import types
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(REPO, "scripts")


class _Missing(Exception):
    pass


class _Collection:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def _state(self):
        if self.name not in self.db.colls:
            # The real driver hands out a handle without checking; the first
            # call on it is what fails.
            raise _Missing(f"collection or view not found: {self.name}")
        return self.db.colls[self.name]

    def properties(self):
        return {"schema": self._state()["schema"]}

    def configure(self, schema=None):
        self._state()["schema"] = schema

    def indexes(self):
        return list(self._state()["indexes"])

    def insert(self, doc, **_):
        self._state().setdefault("docs", []).append(doc)

    def add_index(self, spec):
        self._state()["indexes"].append({"id": f"{self.name}/{len(self._state()['indexes'])}", **spec})


class _Graph:
    def __init__(self, db, name):
        self.db, self.name = db, name

    def edge_definitions(self):
        return [{"edge_collection": e} for e in self.db.graphs[self.name]]

    def create_edge_definition(self, edge_collection, from_vertex_collections, to_vertex_collections):
        self.db.colls.setdefault(edge_collection, {"schema": None, "indexes": []})
        self.db.graphs[self.name].append(edge_collection)


class _Aql:
    def execute(self, query, **_):
        # Every detect on an empty database counts zero documents; every
        # backfill updates none.
        return iter([0]) if query.lstrip().startswith("RETURN LENGTH") else iter([])


class _FreshDb:
    name = "memory"

    def __init__(self):
        self.colls, self.graphs, self.aql = {}, {}, _Aql()

    def has_collection(self, name):
        return name in self.colls

    def create_collection(self, name, **_):
        self.colls[name] = {"schema": None, "indexes": []}

    def collection(self, name):
        return _Collection(self, name)

    def collections(self):
        return [{"name": n} for n in self.colls]

    def has_graph(self, name):
        return name in self.graphs

    def graph(self, name):
        return _Graph(self, name)

    def create_graph(self, name, edge_definitions):
        self.graphs[name] = []
        for edge in edge_definitions:
            _Graph(self, name).create_edge_definition(
                edge["edge_collection"], edge["from_vertex_collections"], edge["to_vertex_collections"])


class TestFreshInstall(unittest.TestCase):
    def setUp(self):
        self.db = _FreshDb()
        db = self.db

        class _Client:
            def __init__(self, *a, **k):
                pass

            def db(self, *a, **k):
                return db

        fake = types.ModuleType("arango")
        fake.ArangoClient = _Client
        saved = {n: sys.modules.get(n) for n in ("arango", "setup_schema", "verify", "migrate")}
        sys.modules["arango"] = fake
        for name in ("setup_schema", "verify", "migrate"):
            sys.modules.pop(name, None)
        sys.path.insert(0, SCRIPTS)

        def restore():
            sys.path.remove(SCRIPTS)
            for name, mod in saved.items():
                if mod is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = mod

        self.addCleanup(restore)
        # Resolve the connection from here, never from the developer's MCP config.
        env = mock.patch.dict(os.environ, {
            "ARANGO_HOSTS": "http://fresh-install.invalid:8529",
            "ARANGO_ROOT_USERNAME": "root", "ARANGO_ROOT_PASSWORD": "x",
            "ARANGO_DEFAULT_DB_NAME": "memory"})
        env.start()
        self.addCleanup(env.stop)

    def _load(self, name):
        spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, f"{name}.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        return mod

    def _run(self, main):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main()
        return code, out.getvalue()

    def test_setup_schema_then_migrate_attach_every_schema(self):
        setup = self._load("setup_schema")
        setup.connect = lambda: self.db
        self.assertIn("pattern_supersedes", setup.SCHEMAS,
                      "the edge-collection schema this test exists for is gone")
        code, out = self._run(setup.main)
        self.assertEqual(code, 0, out)
        self.assertIn("'pattern_supersedes': deferred", out)
        self.assertNotIn("pattern_supersedes", self.db.colls)

        migrate = self._load("migrate")
        code, out = self._run(migrate.main)
        self.assertEqual(code, 0, out)
        for name, schema in setup.SCHEMAS.items():
            self.assertEqual(self.db.colls[name]["schema"], schema, name)

    def test_setup_schema_applies_the_edge_schema_once_the_collection_exists(self):
        setup = self._load("setup_schema")
        setup.connect = lambda: self.db
        self.db.create_collection("pattern_supersedes")
        code, out = self._run(setup.main)
        self.assertEqual(code, 0, out)
        self.assertEqual(self.db.colls["pattern_supersedes"]["schema"],
                         setup.SCHEMAS["pattern_supersedes"])


if __name__ == "__main__":
    unittest.main()
