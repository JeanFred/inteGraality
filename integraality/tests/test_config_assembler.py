"""Unit tests for config_assembler.py."""

import unittest

from ..column import (
    DescriptionColumn,
    LabelColumn,
    PropertyColumn,
    PropertySourceColumn,
    QualifierColumn,
)
from ..config_assembler import ConfigAssembler, ConfigAssemblyException
from ..grouping import GroupingConfiguration
from ..grouping_link import LabelGroupingLink
from ..reference_check import AnyReferenceCheck
from ..sparql_utils import (
    QLeverSparqlQueryEngine,
    WdqsSparqlQueryEngine,
    WdqsV2SparqlQueryEngine,
)


class TestParseConfig(unittest.TestCase):
    def setUp(self):
        self.assembler = ConfigAssembler(site_url="https://www.wikidata.org/wiki/")

    def test_normal_config(self):
        input_config = {
            "grouping_link": "Wikidata:WikiProject Video games/Reports/Platform",
            "grouping_property": "P400",
            "row_no_group": "1",
            "columns": "P136:genre,P404",
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, WdqsSparqlQueryEngine)
        self.assertEqual(
            result.grouping_configuration,
            GroupingConfiguration(
                predicate="wdt:P400",
                grouping_link_type=LabelGroupingLink(
                    template="Wikidata:WikiProject Video games/Reports/Platform/{Len}",
                ),
            ),
        )
        self.assertTrue(result.row_no_group)
        self.assertTrue(result.row_totals)
        self.assertEqual(
            list(result.columns),
            [
                PropertyColumn(property="P136", title="genre"),
                PropertyColumn(property="P404"),
            ],
        )
        self.assertEqual(result.selector_sparql, "wdt:P31/wdt:P279* wd:Q7889")

    def test_captures_raw_facets_not_parsed_forms(self):
        # The hash is defined over the AUTHORED strings: raw_grouping_property is
        # "P400", not the assembled "wdt:P400" predicate; authored_column_keys
        # are the pre-expansion keys (the source expression, not expanded P-ids).
        result = self.assembler.parse_config(
            {
                "grouping_property": "P400",
                "groupings": "Q1,Q2",
                "columns": "P136,P1963(Q5)",
                "selector_sparql": "wdt:P31 wd:Q5",
            }
        )
        self.assertEqual(result.raw_grouping_property, "P400")
        self.assertEqual(result.grouping_configuration.get_predicate(), "wdt:P400")
        self.assertEqual(result.raw_groupings, "Q1,Q2")
        self.assertEqual(result.authored_column_keys, ("P136", "P1963(Q5)"))
        self.assertEqual(result.grouping_link_mode, "link")

    def test_minimal_config(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, WdqsSparqlQueryEngine)
        self.assertEqual(result.selector_sparql, "wdt:P31/wdt:P279* wd:Q7889")
        self.assertEqual(
            result.grouping_configuration,
            GroupingConfiguration(predicate="wdt:P400"),
        )
        self.assertEqual(
            list(result.columns),
            [
                PropertyColumn(property="P136", title="genre"),
                PropertyColumn(property="P404"),
            ],
        )
        self.assertFalse(result.row_no_group)
        self.assertTrue(result.row_totals)
        self.assertEqual(result.grouping_link_mode, "link")

    def test_full_config(self):
        input_config = {
            "grouping_property": "P400",
            "row_no_group": "1",
            "columns": "P136:genre,P404",
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_threshold": "1",
            "property_threshold": "2",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, WdqsSparqlQueryEngine)
        self.assertEqual(result.selector_sparql, "wdt:P31/wdt:P279* wd:Q7889")
        self.assertEqual(
            result.grouping_configuration,
            GroupingConfiguration(predicate="wdt:P400", grouping_threshold=1),
        )
        self.assertEqual(
            list(result.columns),
            [
                PropertyColumn(property="P136", title="genre"),
                PropertyColumn(property="P404"),
            ],
        )
        self.assertTrue(result.row_no_group)
        self.assertTrue(result.row_totals)
        self.assertEqual(result.grouping_link_mode, "link")

    def test_legacy_stats_for_no_group(self):
        """Backwards compatibility: old template param stats_for_no_group still works."""
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "properties": "P136",
            "stats_for_no_group": "1",
        }
        result = self.assembler.parse_config(input_config)
        self.assertTrue(result.row_no_group)

    def test_legacy_stats_for_no_group_disabled(self):
        """stats_for_no_group=0 should be treated as disabled."""
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "properties": "P136",
            "stats_for_no_group": "0",
        }
        result = self.assembler.parse_config(input_config)
        self.assertFalse(result.row_no_group)

    def test_legacy_properties(self):
        """Backwards compatibility: old template param properties maps to columns."""
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "properties": "P136:genre,P404",
        }
        result = self.assembler.parse_config(input_config)
        self.assertEqual(
            list(result.columns),
            [
                PropertyColumn(property="P136", title="genre"),
                PropertyColumn(property="P404"),
            ],
        )

    def test_columns_takes_precedence_over_legacy_properties(self):
        """If both are given, the new columns param wins."""
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136",
            "properties": "P404",
        }
        result = self.assembler.parse_config(input_config)
        self.assertEqual(list(result.columns), [PropertyColumn(property="P136")])

    def test_row_totals_disabled(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136",
            "row_totals": "0",
        }
        result = self.assembler.parse_config(input_config)
        self.assertFalse(result.row_totals)

    def test_row_totals_default(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "properties": "P136",
        }
        result = self.assembler.parse_config(input_config)
        self.assertTrue(result.row_totals)

    def test_row_totals_explicit_enabled(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136",
            "row_totals": "1",
        }
        result = self.assembler.parse_config(input_config)
        self.assertTrue(result.row_totals)

    def test_empty_config(self):
        input_config = {}
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config(input_config)

    def test_insufficient_config(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
        }
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config(input_config)

    def test_config_with_grouping_link_mode_create(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136,P404",
            "grouping_link": "Foo",
            "grouping_link_mode": "create",
        }
        result = self.assembler.parse_config(input_config)
        self.assertEqual(result.grouping_link_mode, "create")

    def test_config_with_invalid_grouping_link_mode(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136,P404",
            "grouping_link_mode": "crate",
        }
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config(input_config)

    def test_config_with_non_integer_grouping_threshold(self):
        # A non-integer threshold is a config error (CONFIG category), not a
        # bare ValueError that would surface as an unclassified failure.
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136,P404",
            "grouping_threshold": "abc",
        }
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config(input_config)

    def test_config_with_qlever_endpoint(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
            "sparql_endpoint": "https://qlever.dev/wikidata/",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, QLeverSparqlQueryEngine)

    def test_config_with_commons_site_url(self):
        assembler = ConfigAssembler(site_url="https://commons.wikimedia.org/wiki/")
        input_config = {
            "selector_sparql": '(p:P170/pq:P4174) "Coyau"',
            "grouping_property": "P571",
            "columns": "P4082,P180",
        }
        result = assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, QLeverSparqlQueryEngine)
        self.assertEqual(
            result.sparql_query_engine.endpoint,
            "https://qlever.dev/api/wikimedia-commons",
        )

    def test_config_with_unsupported_endpoint(self):
        # An unrecognized sparql_endpoint is a config error (CONFIG category),
        # not a bare UnsupportedSparqlEngineException that would surface as an
        # unclassified failure.
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
            "sparql_endpoint": "https://example.com/not-a-sparql-endpoint",
        }
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config(input_config)

    def test_parse_config_does_not_mutate_input(self):
        # parse_config consumes keys via pop() internally; it must do so on a
        # private copy, leaving the caller's dict intact.
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
        }
        before = dict(input_config)
        self.assembler.parse_config(input_config)
        self.assertEqual(input_config, before)

    def test_config_with_wdqs_endpoint(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
            "sparql_endpoint": "query.wikidata.org",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, WdqsSparqlQueryEngine)

    def test_config_with_wdqsv2_endpoint(self):
        input_config = {
            "selector_sparql": "wdt:P31/wdt:P279* wd:Q7889",
            "grouping_property": "P400",
            "columns": "P136:genre,P404",
            "sparql_endpoint": "wdqsv2",
        }
        result = self.assembler.parse_config(input_config)
        self.assertIsInstance(result.sparql_query_engine, WdqsV2SparqlQueryEngine)


class TestParseParams(unittest.TestCase):
    def setUp(self):
        self.assembler = ConfigAssembler(site_url="https://www.wikidata.org/wiki/")

    def test_parse_config_from_params_minimal(self):
        params = [
            "grouping_property=P195",
            "properties=P170:creator,P276",
            "selector_sparql=wdt:P31 wd:Q3305213",
        ]
        expected = {
            "grouping_property": "P195",
            "properties": "P170:creator,P276",
            "selector_sparql": "wdt:P31 wd:Q3305213",
        }
        result = self.assembler.parse_config_from_params(params)
        self.assertEqual(result, expected)

    def test_parse_config_from_params_with_empty_param(self):
        params = [
            "",
            "grouping_property=P195",
            "properties=P170:creator,P276",
            "selector_sparql=wdt:P31 wd:Q3305213",
        ]
        expected = {
            "grouping_property": "P195",
            "properties": "P170:creator,P276",
            "selector_sparql": "wdt:P31 wd:Q3305213",
        }
        result = self.assembler.parse_config_from_params(params)
        self.assertEqual(result, expected)

    def test_parse_config_from_params_with_escaped_pipe(self):
        params = [
            "grouping_property=P195",
            "properties=P170:creator,P276",
            'selector_sparql=REGEX(?id, "^(a{{!}}b)")',
        ]
        expected = {
            "grouping_property": "P195",
            "properties": "P170:creator,P276",
            "selector_sparql": 'REGEX(?id, "^(a|b)")',
        }
        result = self.assembler.parse_config_from_params(params)
        self.assertEqual(result, expected)

    def test_parse_config_from_params_strips_value_whitespace(self):
        # Leading/trailing whitespace (incl. the trailing newline mwparser keeps
        # before }}) must be stripped, else it leaks into the future config hash
        # and a cosmetic reflow would fork config identity.
        params = [
            "grouping_property=P571\n",
            "  selector_sparql = wdt:P31 wd:Q5  ",
        ]
        result = self.assembler.parse_config_from_params(params)
        self.assertEqual(result["grouping_property"], "P571")
        self.assertEqual(result["selector_sparql"], "wdt:P31 wd:Q5")


class TestParseConfigColumns(unittest.TestCase):
    def setUp(self):
        self.assembler = ConfigAssembler(site_url="https://www.wikidata.org/wiki/")

    def test(self):
        properties = "P136:genre,P404"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            PropertyColumn(property="P404"),
        ]
        self.assertEqual(result, expected)

    def test_with_trail_comma(self):
        properties = "P136:genre,P404,"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            PropertyColumn(property="P404"),
        ]
        self.assertEqual(result, expected)

    def test_more_properties(self):
        properties = "P136,P178,P123,P495,P577,P404,P437"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136"),
            PropertyColumn(property="P178"),
            PropertyColumn(property="P123"),
            PropertyColumn(property="P495"),
            PropertyColumn(property="P577"),
            PropertyColumn(property="P404"),
            PropertyColumn(property="P437"),
        ]
        self.assertEqual(result, expected)

    def test_with_qualifier(self):
        properties = "P136:genre,P404,P669/P670"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            PropertyColumn(property="P404"),
            QualifierColumn(property="P669", qualifier="P670"),
        ]
        self.assertEqual(result, expected)

    def test_with_qualifier_and_value(self):
        properties = "P136:genre,P404,P553/Q17459/P670"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            PropertyColumn(property="P404"),
            QualifierColumn(property="P553", value="Q17459", qualifier="P670"),
        ]
        self.assertEqual(result, expected)

    def test_with_label(self):
        properties = "P136:genre,Lbr,P553"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            LabelColumn(language="br"),
            PropertyColumn(property="P553"),
        ]
        self.assertEqual(result, expected)

    def test_with_description(self):
        properties = "P136:genre,Lxy,P553"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            DescriptionColumn(language="xy"),
            PropertyColumn(property="P553"),
        ]
        self.assertEqual(result, expected)

    def test_with_space(self):
        properties = "P131, P17"
        result = self.assembler.parse_config_columns(properties)
        expected = [PropertyColumn(property="P131"), PropertyColumn(property="P17")]
        self.assertEqual(result, expected)

    def test_with_incorrect_syntax(self):
        properties = "P131,Something"
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config_columns(properties)

    def test_with_property_source(self):
        properties = "P1963(Q39715)"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertySourceColumn(source_property="P1963", source_item="Q39715"),
        ]
        self.assertEqual(result, expected)

    def test_with_property_source_hybrid(self):
        properties = "P136:genre,P1963(Q39715),P404"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertyColumn(property="P136", title="genre"),
            PropertySourceColumn(source_property="P1963", source_item="Q39715"),
            PropertyColumn(property="P404"),
        ]
        self.assertEqual(result, expected)

    def test_with_property_source_and_title_rejected(self):
        properties = "P1963(Q39715):genre"
        with self.assertRaises(ConfigAssemblyException):
            self.assembler.parse_config_columns(properties)

    def test_with_property_source_reference_check(self):
        properties = "P1963(Q39715)/S*"
        result = self.assembler.parse_config_columns(properties)
        expected = [
            PropertySourceColumn(
                source_property="P1963",
                source_item="Q39715",
                reference_check=AnyReferenceCheck(),
            )
        ]
        self.assertEqual(result, expected)
