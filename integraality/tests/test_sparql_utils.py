import unittest
from unittest.mock import Mock, patch

import pywikibot
import requests

from ..error_category import ErrorCategory
from ..sparql_utils import (
    BackendUnavailableException,
    QLeverSparqlQueryEngine,
    QueryException,
    QuerySyntaxException,
    QueryTimeoutException,
    SparqlEngineBuilder,
    UnsupportedSparqlEngineException,
    WdqsSparqlQueryEngine,
    WdqsV2SparqlQueryEngine,
    add_prefixes_to_query,
    expand_select_vars,
    get_label_for_variable,
    get_label_key_projections,
    get_labels_for_select_vars,
    validate_query_syntax,
)


class QueryExceptionCategoryTest(unittest.TestCase):
    """Each QueryException subtype carries its honest cause category."""

    def test_base_is_neutral_error(self):
        self.assertEqual(QueryException.error_category, ErrorCategory.ERROR)

    def test_syntax_is_query(self):
        self.assertEqual(QuerySyntaxException.error_category, ErrorCategory.QUERY)

    def test_timeout_is_timeout(self):
        self.assertEqual(QueryTimeoutException.error_category, ErrorCategory.TIMEOUT)

    def test_backend_unavailable_is_transient(self):
        self.assertEqual(
            BackendUnavailableException.error_category, ErrorCategory.TRANSIENT
        )


class WdqsSparqlQueryEngineTest(unittest.TestCase):
    @patch("integraality.sparql_utils.pywikibot.data.sparql.SparqlQuery")
    def test_select(self, mock_sparql_query_class):
        mock_sq = Mock()
        mock_sq.select.return_value = [{"count": "42"}]
        mock_sparql_query_class.return_value = mock_sq

        engine = WdqsSparqlQueryEngine()
        result = engine.select("SELECT (COUNT(*) as ?count) WHERE { ?s ?p ?o }")

        expected = [{"count": "42"}]
        self.assertEqual(result, expected)
        mock_sq.select.assert_called_once_with(
            "SELECT (COUNT(*) as ?count) WHERE { ?s ?p ?o }"
        )

    @patch("integraality.sparql_utils.pywikibot.data.sparql.SparqlQuery")
    def test_select_timeout_error(self, mock_sparql_query_class):
        mock_sq = Mock()
        mock_sq.select.side_effect = pywikibot.exceptions.ApiTimeoutError("Timeout")
        mock_sparql_query_class.return_value = mock_sq

        engine = WdqsSparqlQueryEngine()
        with self.assertRaises(QueryTimeoutException) as cm:
            engine.select("SELECT * WHERE { ?s ?p ?o }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TIMEOUT)
        self.assertIn(
            "The Wikidata Query Service timed out when running a SPARQL query",
            str(cm.exception),
        )
        self.assertEqual(cm.exception.query, "SELECT * WHERE { ?s ?p ?o }")

    @patch("integraality.sparql_utils.pywikibot.data.sparql.SparqlQuery")
    def test_select_none_result_is_transient(self, mock_sparql_query_class):
        # None (not []) means a malformed/error body -> transient failure.
        mock_sq = Mock()
        mock_sq.select.return_value = None
        mock_sparql_query_class.return_value = mock_sq

        engine = WdqsSparqlQueryEngine()
        with self.assertRaises(BackendUnavailableException) as cm:
            engine.select("SELECT (COUNT(*) as ?count) WHERE { ?s ?p ?o }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TRANSIENT)
        self.assertIn(
            "The Wikidata Query Service returned no result",
            str(cm.exception),
        )
        self.assertEqual(
            cm.exception.query, "SELECT (COUNT(*) as ?count) WHERE { ?s ?p ?o }"
        )

    @patch("integraality.sparql_utils.pywikibot.data.sparql.SparqlQuery")
    def test_select_empty_list_passes_through(self, mock_sparql_query_class):
        # A successful empty query returns [] (not None) and must pass through.
        mock_sq = Mock()
        mock_sq.select.return_value = []
        mock_sparql_query_class.return_value = mock_sq

        engine = WdqsSparqlQueryEngine()
        result = engine.select("SELECT ?grouping WHERE { ?s ?p ?o } GROUP BY ?grouping")

        self.assertEqual(result, [])

    @patch("integraality.sparql_utils.pywikibot.data.sparql.SparqlQuery")
    def test_select_invalid_syntax_not_sent(self, mock_sparql_query_class):
        mock_sq = Mock()
        mock_sparql_query_class.return_value = mock_sq

        engine = WdqsSparqlQueryEngine()
        with self.assertRaises(QuerySyntaxException):
            engine.select("SELECT X")

        mock_sq.select.assert_not_called()


def _make_sparql_response(status_code, headers=None):
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    response._content = (
        b'{"results": {"bindings": '
        b'[{"entity": {"value": "http://www.wikidata.org/entity/Q1"}}]}}'
    )
    return response


class QLeverSparqlQueryEngineTest(unittest.TestCase):
    def setUp(self):
        self.engine = QLeverSparqlQueryEngine()

    @patch("requests.get")
    def test_select_success(self, mock_get):
        mock_response = Mock()
        mock_response.json.return_value = {
            "results": {
                "bindings": [
                    {"entity": {"value": "http://www.wikidata.org/entity/Q1"}},
                    {"entity": {"value": "http://www.wikidata.org/entity/Q2"}},
                ]
            }
        }
        mock_get.return_value = mock_response

        result = self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        expected = [
            {"entity": "http://www.wikidata.org/entity/Q1"},
            {"entity": "http://www.wikidata.org/entity/Q2"},
        ]
        self.assertEqual(result, expected)

    @patch("requests.get")
    def test_select_timeout_error(self, mock_get):
        mock_get.side_effect = requests.exceptions.Timeout("Request timed out")

        with self.assertRaises(QueryTimeoutException) as cm:
            self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TIMEOUT)
        self.assertIn("QLever timed out", str(cm.exception))
        self.assertIsNotNone(cm.exception.query)

    @patch("requests.get")
    def test_select_503(self, mock_get):
        mock_get.side_effect = requests.exceptions.HTTPError()

        with self.assertRaises(BackendUnavailableException) as cm:
            self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TRANSIENT)
        self.assertIn("QLever is not available", str(cm.exception))
        self.assertIsNotNone(cm.exception.query)

    @patch("requests.get")
    def test_select_connection_error_is_transient(self, mock_get):
        mock_get.side_effect = requests.exceptions.ConnectionError("unreachable")

        with self.assertRaises(BackendUnavailableException) as cm:
            self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TRANSIENT)
        self.assertIn("QLever is not available", str(cm.exception))

    @patch("requests.get")
    def test_select_invalid_syntax_not_sent(self, mock_get):
        with self.assertRaises(QuerySyntaxException):
            self.engine.select("SELECT X")

        mock_get.assert_not_called()

    @patch("requests.get")
    def test_select_sends_user_agent(self, mock_get):
        mock_get.return_value = _make_sparql_response(200)

        self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        user_agent = mock_get.call_args.kwargs["headers"]["User-Agent"]
        self.assertTrue(user_agent.startswith("inteGraality "))

    @patch("time.sleep")
    @patch("requests.get")
    def test_select_retries_on_429(self, mock_get, mock_sleep):
        mock_get.side_effect = [
            _make_sparql_response(429),
            _make_sparql_response(429),
            _make_sparql_response(200),
        ]
        result = self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(result, [{"entity": "http://www.wikidata.org/entity/Q1"}])
        self.assertEqual(mock_get.call_count, 3)
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [2, 4])

    @patch("time.sleep")
    @patch("requests.get")
    def test_select_429_honours_retry_after(self, mock_get, mock_sleep):
        mock_get.side_effect = [
            _make_sparql_response(429, {"Retry-After": "7"}),
            _make_sparql_response(429, {"Retry-After": "600"}),
            _make_sparql_response(200),
        ]

        self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        # The second, excessive Retry-After is capped at retry_max_delay.
        self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [7, 30])

    @patch("time.sleep")
    @patch("requests.get")
    def test_select_429_gives_up_after_max_retries(self, mock_get, mock_sleep):
        mock_get.return_value = _make_sparql_response(429)

        with self.assertRaises(BackendUnavailableException) as cm:
            self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(cm.exception.error_category, ErrorCategory.TRANSIENT)
        self.assertIn("rate-limited", str(cm.exception))
        self.assertEqual(mock_get.call_count, self.engine.max_retries + 1)
        self.assertEqual(mock_sleep.call_count, self.engine.max_retries)

    @patch("time.sleep")
    @patch("requests.get")
    def test_select_other_http_error_not_retried(self, mock_get, mock_sleep):
        mock_get.return_value = _make_sparql_response(503)

        with self.assertRaises(BackendUnavailableException):
            self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(mock_get.call_count, 1)
        mock_sleep.assert_not_called()

    def test_transform_response_valid(self):
        data = {
            "results": {
                "bindings": [
                    {"entity": {"value": "http://www.wikidata.org/entity/Q1"}},
                    {"count": {"value": "42"}},
                ]
            }
        }
        result = self.engine._transform_response(data)
        expected = [{"entity": "http://www.wikidata.org/entity/Q1"}, {"count": "42"}]
        self.assertEqual(result, expected)

    def test_transform_response_empty(self):
        empty_data = {}
        result = self.engine._transform_response(empty_data)
        self.assertEqual(result, [])

    def test_transform_response_grouping_query(self):
        # Test with actual QLever API response format
        grouping_data = {
            "results": {
                "bindings": [
                    {
                        "grouping": {
                            "type": "uri",
                            "value": "http://www.wikidata.org/entity/Q2047427",
                        },
                        "higher_grouping": {"type": "literal", "value": "CHN"},
                        "grouping_link_value": {
                            "type": "literal",
                            "value": "The Palace Museum",
                            "xml:lang": "en",
                        },
                        "count": {
                            "datatype": "http://www.w3.org/2001/XMLSchema#int",
                            "type": "literal",
                            "value": "46762",
                        },
                    },
                    {
                        "grouping": {
                            "type": "uri",
                            "value": "http://www.wikidata.org/entity/Q812285",
                        },
                        "count": {
                            "datatype": "http://www.w3.org/2001/XMLSchema#int",
                            "type": "literal",
                            "value": "18009",
                        },
                    },
                ]
            }
        }
        result = self.engine._transform_response(grouping_data)
        expected = [
            {
                "grouping": "http://www.wikidata.org/entity/Q2047427",
                "higher_grouping": "CHN",
                "grouping_link_value": "The Palace Museum",
                "count": "46762",
            },
            {"grouping": "http://www.wikidata.org/entity/Q812285", "count": "18009"},
        ]
        self.assertEqual(result, expected)


class WdqsV2SparqlQueryEngineTest(unittest.TestCase):
    def setUp(self):
        self.engine = WdqsV2SparqlQueryEngine()

    def test_endpoint(self):
        self.assertEqual(self.engine.endpoint, "https://query-next.wikidata.org/sparql")

    def test_ui_url(self):
        self.assertEqual(self.engine.ui_url, "https://query-next.wikidata.org/")

    @patch("requests.get")
    def test_does_not_prepend_prefixes(self, mock_get):
        # wdqs-proxy adds standard prefixes; sending them again would cause a
        # duplicate PREFIX parse error on the backend.
        mock_get.return_value = _make_sparql_response(200)
        query = "SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }"

        self.engine.select(query)

        sent_query = mock_get.call_args.kwargs["params"]["query"]
        self.assertNotIn("PREFIX wd:", sent_query)
        self.assertEqual(sent_query, query)

    @patch("time.sleep")
    @patch("requests.get")
    def test_inherits_429_retry(self, mock_get, mock_sleep):
        mock_get.side_effect = [
            _make_sparql_response(429),
            _make_sparql_response(200),
        ]

        result = self.engine.select("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(result, [{"entity": "http://www.wikidata.org/entity/Q1"}])


class AddPrefixesToQueryTest(unittest.TestCase):
    def test_add_prefixes_to_query(self):
        query = "SELECT ?item WHERE { ?item wdt:P31 wd:Q5 }"
        result = add_prefixes_to_query(query)

        self.assertIn("PREFIX wd: <http://www.wikidata.org/entity/>", result)
        self.assertIn("PREFIX wdt: <http://www.wikidata.org/prop/direct/>", result)
        self.assertIn(query, result)
        self.assertTrue(result.endswith(query))


class ValidateQuerySyntaxTest(unittest.TestCase):
    def test_valid_simple_query(self):
        validate_query_syntax("SELECT ?entity WHERE { ?entity wdt:P31 wd:Q5 }")

    def test_valid_aggregate_query(self):
        validate_query_syntax(
            "SELECT ?g (COUNT(DISTINCT ?e) as ?count) WHERE { ?e wdt:P1 ?g } "
            "GROUP BY ?g HAVING (?count >= 20)"
        )

    def test_valid_query_with_minus(self):
        validate_query_syntax(
            "SELECT (COUNT(*) as ?count) WHERE { "
            "?entity wdt:P31 wd:Q5 . MINUS { ?entity wdt:P1 _:b28. } }"
        )

    def test_generated_label_fragment_is_parseable(self):
        # Feed the actual generator output through the validator so this
        # breaks if get_label_for_variable produces invalid SPARQL.
        lines = get_label_for_variable("?entity", "?entityLabel")
        fragment = "\n".join(
            line.replace("{{", "{").replace("}}", "}") for line in lines
        )
        query = f"SELECT ?entity ?entityLabel WHERE {{ ?entity wdt:P31 wd:Q5 .\n{fragment}\n}}"
        validate_query_syntax(query)

    def test_invalid_query_raises(self):
        with self.assertRaises(QuerySyntaxException) as cm:
            validate_query_syntax("SELECT X")
        self.assertIn("syntax error", str(cm.exception))
        # The rdflib parser verdict is included so the UI can surface what is
        # wrong, not just that something is.
        self.assertIn("Parser error:", str(cm.exception))
        self.assertEqual(cm.exception.query, "SELECT X")

    def test_blazegraph_extension_rejected(self):
        # rdflib parses standard SPARQL 1.1; Blazegraph hint: is rejected.
        # This is intended (fail-closed) as WDQS moves off Blazegraph.
        with self.assertRaises(QuerySyntaxException):
            validate_query_syntax(
                "SELECT ?e WHERE { ?e wdt:P31 wd:Q5 . "
                'hint:Query hint:optimizer "None". }'
            )


class SparqlEngineBuilderTest(unittest.TestCase):
    def test_create_qlever_engine_url(self):
        engine = SparqlEngineBuilder.make("https://qlever.dev/api/wikidata")
        self.assertIsInstance(engine, QLeverSparqlQueryEngine)
        self.assertEqual(engine.endpoint, "https://qlever.dev/api/wikidata")

    def test_create_qlever_engine_name(self):
        engine = SparqlEngineBuilder.make("qlever")
        self.assertIsInstance(engine, QLeverSparqlQueryEngine)
        self.assertEqual(engine.endpoint, "https://qlever.dev/api/wikidata")

    def test_create_qlever_engine_commons_from_site_url(self):
        engine = SparqlEngineBuilder.make(
            site_url="https://commons.wikimedia.org/wiki/"
        )
        self.assertIsInstance(engine, QLeverSparqlQueryEngine)
        self.assertEqual(engine.endpoint, "https://qlever.dev/api/wikimedia-commons")

    def test_create_qlever_engine_commons_ignores_sparql_endpoint(self):
        engine = SparqlEngineBuilder.make(
            sparql_endpoint="qlever",
            site_url="https://commons.wikimedia.org/wiki/",
        )
        self.assertIsInstance(engine, QLeverSparqlQueryEngine)
        self.assertEqual(engine.endpoint, "https://qlever.dev/api/wikimedia-commons")

    def test_create_wdqs_engine_wdqs(self):
        engine = SparqlEngineBuilder.make("query.wikidata.org")
        self.assertIsInstance(engine, WdqsSparqlQueryEngine)

    def test_create_wdqs_engine_default(self):
        engine = SparqlEngineBuilder.make()
        self.assertIsInstance(engine, WdqsSparqlQueryEngine)

    def test_create_wdqs_engine_unsupported(self):
        with self.assertRaises(UnsupportedSparqlEngineException):
            SparqlEngineBuilder.make("foo")

    def test_create_wdqsv2_engine_name(self):
        engine = SparqlEngineBuilder.make("wdqsv2")
        self.assertIsInstance(engine, WdqsV2SparqlQueryEngine)

    def test_create_wdqsv2_engine_name_case_insensitive(self):
        engine = SparqlEngineBuilder.make("WDQSv2")
        self.assertIsInstance(engine, WdqsV2SparqlQueryEngine)

    def test_create_wdqsv2_engine_url(self):
        engine = SparqlEngineBuilder.make("https://query-next.wikidata.org/sparql")
        self.assertIsInstance(engine, WdqsV2SparqlQueryEngine)


class GetLabelForVariableTest(unittest.TestCase):
    def test_get_label_for_variable(self):
        result = get_label_for_variable("?item", "?label")
        expected = [
            "  OPTIONAL {{",
            "    ?item rdfs:label ?itemlabelMUL.",
            "    FILTER(lang(?itemlabelMUL)='mul')",
            "  }}.",
            "  OPTIONAL {{",
            "    ?item rdfs:label ?itemlabelEN.",
            "    FILTER(lang(?itemlabelEN)='en')",
            "  }}.",
            "  BIND(COALESCE(?itemlabelEN, ?itemlabelMUL) AS ?label).",
        ]
        self.assertListEqual(result, expected)

    def test_get_label_for_variable_french(self):
        result = get_label_for_variable("?item", "?label", lang="fr")
        expected = [
            "  OPTIONAL {{",
            "    ?item rdfs:label ?itemlabelMUL.",
            "    FILTER(lang(?itemlabelMUL)='mul')",
            "  }}.",
            "  OPTIONAL {{",
            "    ?item rdfs:label ?itemlabelFR.",
            "    FILTER(lang(?itemlabelFR)='fr')",
            "  }}.",
            "  BIND(COALESCE(?itemlabelFR, ?itemlabelMUL) AS ?label).",
        ]
        self.assertListEqual(result, expected)

    def test_get_label_for_variable_mul(self):
        result = get_label_for_variable("?item", "?label", lang="mul")
        expected = [
            "  OPTIONAL {{",
            "    ?item rdfs:label ?itemlabelMUL.",
            "    FILTER(lang(?itemlabelMUL)='mul')",
            "  }}.",
            "  BIND(?itemlabelMUL AS ?label).",
        ]
        self.assertListEqual(result, expected)


class ExpandSelectVarsTest(unittest.TestCase):
    def test_single_variable(self):
        result = expand_select_vars(["?entity"])
        self.assertEqual(result, "?entity ?entityLabel")

    def test_two_variables(self):
        result = expand_select_vars(["?entity", "?value"])
        self.assertEqual(result, "?entity ?entityLabel ?value ?valueLabel")

    def test_three_variables(self):
        result = expand_select_vars(["?entity", "?value", "?refValue"])
        self.assertEqual(
            result, "?entity ?entityLabel ?value ?valueLabel ?refValue ?refValueLabel"
        )

    def test_empty_list(self):
        result = expand_select_vars([])
        self.assertEqual(result, "")


class GetLabelsForSelectVarsTest(unittest.TestCase):
    def test_single_variable(self):
        result = get_labels_for_select_vars(["?entity"])
        self.assertIn("?entity rdfs:label", result)
        self.assertIn("?entityLabel", result)

    def test_two_variables(self):
        result = get_labels_for_select_vars(["?entity", "?value"])
        self.assertIn("?entityLabel", result)
        self.assertIn("?valueLabel", result)

    def test_empty_list(self):
        result = get_labels_for_select_vars([])
        self.assertEqual(result, "\n")

    def test_possibly_unbound_variable_joins_on_label_key(self):
        # An unbound ?value on the left of the label OPTIONAL would match
        # every labelled item, so the lookup must join on the label key.
        result = get_labels_for_select_vars(["?entity", "?value"])
        self.assertIn("?entity rdfs:label", result)
        self.assertIn("?_valueLabelKey rdfs:label", result)
        self.assertNotIn("?value rdfs:label", result)
        self.assertIn("AS ?valueLabel)", result)


class GetLabelKeyProjectionsTest(unittest.TestCase):
    def test_entity_needs_no_key(self):
        self.assertEqual(get_label_key_projections(["?entity"]), "")

    def test_empty_list(self):
        self.assertEqual(get_label_key_projections([]), "")

    def test_other_variables_get_coalesced_keys(self):
        result = get_label_key_projections(["?entity", "?value", "?refValue"])
        self.assertEqual(
            result,
            "(COALESCE(?value, <urn:integraality:unbound>) AS ?_valueLabelKey) "
            "(COALESCE(?refValue, <urn:integraality:unbound>) AS ?_refValueLabelKey)",
        )

    def test_drilldown_shape_is_valid_sparql(self):
        select_vars = ["?entity", "?value"]
        query = (
            f"SELECT {expand_select_vars(select_vars)} WHERE {{\n"
            f"  {{ SELECT DISTINCT ?entity ?value "
            f"{get_label_key_projections(select_vars)} WHERE {{\n"
            "    ?entity wdt:P31 wd:Q5 .\n"
            "    OPTIONAL { ?entity wdt:P21 ?value }\n"
            "  } }\n"
            f"{get_labels_for_select_vars(select_vars)}"
            "}\n"
        )
        validate_query_syntax(query)
