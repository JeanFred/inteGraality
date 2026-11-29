import os
import textwrap
import unittest
from tempfile import NamedTemporaryFile

from .query_extraction import collect_queries, extract_queries_from_file


class ExtractQueriesFromFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = []

    def tearDown(self):
        for f in self._tmp:
            os.unlink(f)

    def _write_tmp(self, source):
        with NamedTemporaryFile(mode="w", suffix=".py", delete=False) as f:
            f.write(textwrap.dedent(source))
            self._tmp.append(f.name)
            return f.name

    def test_extracts_query_variable(self):
        path = self._write_tmp("""\
            class Foo:
                def test_x(self):
                    query = "SELECT ?x WHERE { ?x ?y ?z }"
        """)
        self.assertEqual(
            list(extract_queries_from_file(path)),
            [("Foo", "test_x", "SELECT ?x WHERE { ?x ?y ?z }")],
        )

    def test_extracts_expected_variable(self):
        path = self._write_tmp("""\
            class Foo:
                def test_x(self):
                    expected = "SELECT ?x WHERE { ?x ?y ?z }"
        """)
        self.assertEqual(
            list(extract_queries_from_file(path)),
            [("Foo", "test_x", "SELECT ?x WHERE { ?x ?y ?z }")],
        )

    def test_ignores_non_select(self):
        path = self._write_tmp("""\
            class Foo:
                def test_x(self):
                    expected = "INSERT { ?x ?y ?z }"
        """)
        self.assertEqual(list(extract_queries_from_file(path)), [])

    def test_strips_whitespace(self):
        path = self._write_tmp("""\
            class Foo:
                def test_x(self):
                    expected = '''
                        SELECT ?x WHERE { ?x ?y ?z }
                    '''
        """)
        result = list(extract_queries_from_file(path))
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0][2].startswith("SELECT"))

    def test_top_level_function(self):
        path = self._write_tmp("""\
            def test_x():
                query = "SELECT ?x WHERE { ?x ?y ?z }"
        """)
        self.assertEqual(
            list(extract_queries_from_file(path)),
            [("", "test_x", "SELECT ?x WHERE { ?x ?y ?z }")],
        )


class CollectQueriesTest(unittest.TestCase):
    def test_deduplicates_across_modules(self):
        # Passing the same module twice must not duplicate queries.
        once = collect_queries(["test_property_statistics.py"])
        twice = collect_queries(
            ["test_property_statistics.py", "test_property_statistics.py"]
        )
        self.assertEqual(len(once), len(twice))

    def test_returns_four_tuples(self):
        result = collect_queries(["test_property_statistics.py"])
        self.assertTrue(len(result) > 0)
        _class_name, _method, test_id, query = result[0]
        self.assertIn("/", test_id)
        self.assertTrue(query.upper().startswith("SELECT"))
