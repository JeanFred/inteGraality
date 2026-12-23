"""Unit tests for pages_processor.py."""

import argparse
import json
import typing
import unittest
from unittest.mock import MagicMock, patch

import fakeredis

from ..column import ColumnMaker, PropertyColumn, PropertySourceColumn
from ..column_source import ColumnSourceException
from ..config import ParsedConfig
from ..grouping import GroupingConfiguration, ItemGroupingType
from ..line import Grouping, ItemGrouping, NoGroupGrouping, TotalsGrouping
from ..pages_processor import (
    ConfigException,
    NoEndTemplateException,
    NoStartTemplateException,
    PagesProcessor,
    RunContext,
    TransientServerException,
    UnsupportedWikiException,
    _build_prev_rank_lookup,
    main,
    resolve_wiki,
    validate_wiki_url,
)
from ..sparql_utils import QueryException, QueryTimeoutException, SparqlQueryEngine


class RecordingEngine(SparqlQueryEngine):
    """A picklable engine that counts live queries (class-level, so the count
    survives the Redis pickle round-trip) and returns a dateTime datatype."""

    name = "Recording"
    calls = 0

    def _do_select(self, query):
        type(self).calls += 1
        return [{"datatype": "http://www.w3.org/2001/XMLSchema#dateTime"}]


class ValidateWikiUrlTest(unittest.TestCase):
    def test_accepts_supported_wikis(self):
        for url, host in [
            ("https://www.wikidata.org/wiki/", "www.wikidata.org"),
            ("https://commons.wikimedia.org/wiki/", "commons.wikimedia.org"),
            ("https://meta.wikimedia.org/wiki/", "meta.wikimedia.org"),
        ]:
            self.assertEqual(validate_wiki_url(url), host)

    def test_rejects_bare_domain(self):
        # wikidata.org without www. is not in the allowlist.
        with self.assertRaises(UnsupportedWikiException):
            validate_wiki_url("https://wikidata.org/wiki/")

    def test_rejects_unsupported_wiki_family(self):
        for url in [
            "https://he.wikipedia.org/wiki/",
            "https://fr.wiktionary.org/wiki/",
        ]:
            with self.assertRaises(UnsupportedWikiException):
                validate_wiki_url(url)

    def test_rejects_non_wikimedia_host(self):
        with self.assertRaises(UnsupportedWikiException):
            validate_wiki_url("https://proxy.example/https/www.wikidata.org/wiki/")

    def test_rejects_lookalike_host(self):
        for url in [
            "https://wikidata.org.evil.example/wiki/",
            "https://www.wikidata.org.proxy.example/wiki/Foo",
            "https://www-wikidata-org.proxy.example/wiki/Foo",
        ]:
            with self.assertRaises(UnsupportedWikiException):
                validate_wiki_url(url)

    def test_rejects_non_http_scheme(self):
        with self.assertRaises(UnsupportedWikiException):
            validate_wiki_url("file:///etc/passwd")

    def test_rejects_bytes_url_without_crashing(self):
        with self.assertRaises(UnsupportedWikiException):
            validate_wiki_url(b"https://proxy.example/")

    def test_constructor_rejects_bad_url(self):
        with self.assertRaises(UnsupportedWikiException):
            PagesProcessor(url="https://proxy.example/https/www.wikidata.org/wiki/")


class ResolveWikiTest(unittest.TestCase):
    def test_wiki_param_returns_hostname_and_base_url(self):
        for host, expected_base in [
            ("www.wikidata.org", "https://www.wikidata.org/wiki/"),
            ("commons.wikimedia.org", "https://commons.wikimedia.org/wiki/"),
            ("meta.wikimedia.org", "https://meta.wikimedia.org/wiki/"),
        ]:
            hostname, base_url = resolve_wiki(wiki=host)
            self.assertEqual(hostname, host)
            self.assertEqual(base_url, expected_base)

    def test_url_param_rejected(self):
        with self.assertRaises(UnsupportedWikiException) as ctx:
            resolve_wiki(url="https://www.wikidata.org/wiki/Foo")
        self.assertIn("url=", str(ctx.exception))

    def test_wiki_param_ignores_url_when_both_given(self):
        hostname, _base_url = resolve_wiki(
            wiki="commons.wikimedia.org",
            url="https://www.wikidata.org/wiki/Foo",
        )
        self.assertEqual(hostname, "commons.wikimedia.org")

    def test_rejects_disallowed_host_via_wiki(self):
        for host in ["evil.example", "wikidata.org", "https://www.wikidata.org/wiki/"]:
            with self.assertRaises(UnsupportedWikiException):
                resolve_wiki(wiki=host)

    def test_rejects_neither_param(self):
        with self.assertRaises(UnsupportedWikiException):
            resolve_wiki()

    def test_normalises_wiki_to_lowercase(self):
        hostname, _ = resolve_wiki(wiki="WWW.WIKIDATA.ORG")
        self.assertEqual(hostname, "www.wikidata.org")


class ProcessortTest(unittest.TestCase):
    def setUp(self):
        fake_cache_client = fakeredis.FakeStrictRedis()
        self.processor = PagesProcessor(cache_client=fake_cache_client)


class TestGroupingTypeCaching(ProcessortTest):
    """The grouping type is resolved before caching, so a cache hit builds a
    PropertyStatistics without re-running the live type-detection query."""

    def _unresolved_config(self, engine):
        return ParsedConfig(
            selector_sparql="wdt:P31 wd:Q5",
            columns=(ColumnMaker.make("P585", None),),
            grouping_configuration=GroupingConfiguration(predicate="wdt:P585"),
            grouping_link_mode="link",
            sparql_query_engine=engine,
        )

    def _patched_page(self, engine):
        """Stub the assembler so parse_config yields our unresolved config."""
        start_tpl = MagicMock()
        start_tpl.title.return_value = "Property dashboard"
        end_tpl = MagicMock()
        end_tpl.title.return_value = "Property dashboard end"
        page = MagicMock()
        page.title.return_value = "User:Foo/Dashboard"
        page.templatesWithParams.return_value = [(start_tpl, []), (end_tpl, [])]
        assembler = self.processor.config_assembler
        return page, (
            patch.object(assembler, "parse_config_from_params", return_value={}),
            patch.object(
                assembler,
                "parse_config",
                return_value=self._unresolved_config(engine),
            ),
        )

    def test_cache_hit_does_not_query(self):
        RecordingEngine.calls = 0
        engine = RecordingEngine()
        page, patches = self._patched_page(engine)
        with patches[0], patches[1]:
            self.processor.make_stats_object_arguments_for_page(page)

        # The cached config carries a resolved type...
        cached = self.processor.cache.get_cache_value(
            self.processor.make_cache_key(page.title())
        )
        self.assertIsNotNone(cached.grouping_configuration.grouping_type)

        # ...so a cache hit rebuilds PropertyStatistics with no live query.
        RecordingEngine.calls = 0
        stats = self.processor.make_stats_object_for_page_title(page.title())
        self.assertEqual(RecordingEngine.calls, 0)
        self.assertIsNotNone(stats.grouping_configuration.grouping_type)


class TestColumnSourceResolution(ProcessortTest):
    """Pxxx(Qyyy) column sources are expanded (via the Wikidata repo) into
    concrete columns before the config is cached, so a cache hit and
    PropertyStatistics see a plain column list."""

    def _unresolved_config(self):
        return ParsedConfig(
            selector_sparql="wdt:P31 wd:Q39715",
            columns=(
                PropertyColumn(property="P136"),
                PropertySourceColumn(source_property="P1963", source_item="Q39715"),
                PropertyColumn(property="P404"),
            ),
            grouping_configuration=GroupingConfiguration(
                predicate="wdt:P585", grouping_type=ItemGroupingType()
            ),
            grouping_link_mode="link",
            sparql_query_engine=RecordingEngine(),
        )

    def _patched_page(self):
        start_tpl = MagicMock()
        start_tpl.title.return_value = "Property dashboard"
        end_tpl = MagicMock()
        end_tpl.title.return_value = "Property dashboard end"
        page = MagicMock()
        page.title.return_value = "User:Foo/Dashboard"
        page.templatesWithParams.return_value = [(start_tpl, []), (end_tpl, [])]
        assembler = self.processor.config_assembler
        return page, (
            patch.object(assembler, "parse_config_from_params", return_value={}),
            patch.object(
                assembler, "parse_config", return_value=self._unresolved_config()
            ),
        )

    def test_source_is_expanded_before_caching(self):
        page, patches = self._patched_page()
        # Stub the resolver so no live API call is made; it returns the fully
        # expanded, position-preserved column list.
        expanded = [
            PropertyColumn(property="P136"),
            PropertyColumn(property="P31"),
            PropertyColumn(property="P625"),
            PropertyColumn(property="P404"),
        ]
        with (
            patches[0],
            patches[1],
            patch("integraality.pages_processor.ColumnSourceResolver") as resolver_cls,
        ):
            resolver_cls.return_value.resolve_placeholders.return_value = expanded
            config = self.processor.make_stats_object_arguments_for_page(page)

        # The resolver was handed the parsed columns (with the placeholder)...
        resolver_cls.return_value.resolve_placeholders.assert_called_once()
        (passed_columns,), _ = resolver_cls.return_value.resolve_placeholders.call_args
        self.assertTrue(
            any(isinstance(c, PropertySourceColumn) for c in passed_columns)
        )
        # ...and its expanded result is what ends up in the config.
        self.assertEqual(list(config.columns), expanded)
        # The cached config carries the expanded columns (no placeholder).
        cached = self.processor.cache.get_cache_value(
            self.processor.make_cache_key(page.title())
        )
        self.assertFalse(
            any(isinstance(c, PropertySourceColumn) for c in cached.columns)
        )

    def test_source_error_is_config_exception(self):
        page, patches = self._patched_page()
        with (
            patches[0],
            patches[1],
            patch("integraality.pages_processor.ColumnSourceResolver") as resolver_cls,
        ):
            resolver_cls.return_value.resolve_placeholders.side_effect = (
                ColumnSourceException("Q404 does not exist")
            )
            with self.assertRaises(ConfigException):
                self.processor.make_stats_object_arguments_for_page(page)


class TestReplaceInPage(ProcessortTest):
    def setUp(self):
        self.processor = PagesProcessor()
        self.text = """
Head
{{Property dashboard start
|properties=P136:genre,P404
|grouping_property=P400
|row_no_group=1
|selector_sparql=wdt:P31/wdt:P279* wd:Q7889
|target_page_title=Wikidata:WikiProject Video games/Statistics/Platform
|grouping_link=Wikidata::WikiProject Video games/Reports/Platform
}}
foo
{{Property dashboard end}}
Bottom
"""
        self.final_text = """
Head
{{Property dashboard start
|properties=P136:genre,P404
|grouping_property=P400
|row_no_group=1
|selector_sparql=wdt:P31/wdt:P279* wd:Q7889
|target_page_title=Wikidata:WikiProject Video games/Statistics/Platform
|grouping_link=Wikidata::WikiProject Video games/Reports/Platform
}}
bar
{{Property dashboard end}}
Bottom
"""

    def test_replace_in_page(self):
        result = self.processor.replace_in_page("bar", self.text)
        self.assertEqual(result, self.final_text)

    def test_replace_in_page_escaped_pipe(self):
        text = self.text.replace("wd:Q7889", "{{!}}")
        final_text = self.final_text.replace("wd:Q7889", "{{!}}")
        result = self.processor.replace_in_page("bar", text)
        self.assertEqual(result, final_text)


class TestMigrateTemplateParams(ProcessortTest):
    def test_renames_deprecated_param(self):
        text = (
            "{{Property dashboard\n|stats_for_no_group=1\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertIn("|row_no_group=1", result)
        self.assertNotIn("stats_for_no_group", result)

    def test_leaves_current_param_unchanged(self):
        text = (
            "{{Property dashboard\n|row_no_group=1\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertEqual(result, text)

    def test_renames_properties_to_columns(self):
        text = (
            "{{Property dashboard\n|properties=P136\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertIn("|columns=P136", result)
        self.assertNotIn("properties", result)

    def test_renames_drops_deprecated_when_new_present(self):
        """If both names are present, drop the deprecated one (no duplicate)."""
        text = (
            "{{Property dashboard\n|columns=P136\n|properties=P404\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertEqual(result.count("|columns="), 1)
        self.assertIn("|columns=P136", result)
        self.assertNotIn("properties", result)

    def test_no_false_match(self):
        text = (
            "{{Property dashboard\n|grouping_property=P136\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertEqual(result, text)

    def test_does_not_match_substring(self):
        """A param whose name contains the old name as a substring is not affected."""
        text = (
            "{{Property dashboard\n|my_stats_for_no_group=1\n}}\n"
            "table\n{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertEqual(result, text)

    def test_scoped_to_template(self):
        """Text outside the template block is not modified."""
        text = (
            "Some docs mentioning |stats_for_no_group=1 outside.\n"
            "{{Property dashboard\n|stats_for_no_group=1\n}}\n"
            "Table content\n"
            "{{Property dashboard end}}"
        )
        result = self.processor.migrate_template_params(text)
        self.assertIn("|row_no_group=1", result)
        # The occurrence outside the template is preserved
        self.assertIn("Some docs mentioning |stats_for_no_group=1 outside.", result)


class TestMain(unittest.TestCase):
    def setUp(self):
        patcher1 = patch("integraality.pages_processor.PagesProcessor", autospec=True)
        self.mock_pages_processor = patcher1.start()
        self.addCleanup(patcher1.stop)

        patcher2 = patch("argparse.ArgumentParser.parse_args", autospec=True)
        self.mock_args = patcher2.start()
        self.addCleanup(patcher2.stop)

    def test_main_url_argument(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=False,
            snapshot_configurations=False,
            page=None,
            limit=None,
        )
        main()
        self.mock_pages_processor.assert_called_once_with(url)
        self.mock_pages_processor.return_value.process_all.assert_called_once_with(
            limit=None
        )

    def test_main_page_argument(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=False,
            snapshot_configurations=False,
            page="Bar/Dashboard",
            limit=None,
        )
        main()
        self.mock_pages_processor.assert_called_once_with(url)
        self.mock_pages_processor.return_value.process_one_page.assert_called_once_with(
            "Bar/Dashboard"
        )

    def test_main_populate_registry_argument(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=True,
            page=None,
            limit=None,
        )
        main()
        self.mock_pages_processor.assert_called_once_with(url)
        self.mock_pages_processor.return_value.populate_registry.assert_called_once_with(
            limit=None
        )

    def test_main_limit_argument(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=False,
            snapshot_configurations=False,
            page=None,
            limit=5,
        )
        main()
        self.mock_pages_processor.return_value.process_all.assert_called_once_with(
            limit=5
        )

    def test_main_snapshot_configurations_argument(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=False,
            snapshot_configurations=True,
            page=None,
            limit=None,
        )
        main()
        snapshot = self.mock_pages_processor.return_value.snapshot_configurations
        snapshot.assert_called_once_with(limit=None)

    def test_main_limit_argument_with_populate_registry(self):
        url = "Foo"
        self.mock_args.return_value = argparse.Namespace(
            url=url,
            warm_cache_only=False,
            populate_registry=True,
            page=None,
            limit=5,
        )
        main()
        self.mock_pages_processor.return_value.populate_registry.assert_called_once_with(
            limit=5
        )


class TestPopulateRegistryDerivesBrowseDimensions(ProcessortTest):
    """populate_registry validates pages and derives browse dimensions."""

    def _dashboard_page(self):
        """A mock page that looks like a genuine dashboard."""
        namespace = MagicMock()
        namespace.canonical_name = "Project"
        namespace.custom_name = "Wikidata"

        page = MagicMock()
        page.site.hostname.return_value = "www.wikidata.org"
        page.pageid = 42
        page.full_url.return_value = (
            "https://www.wikidata.org/wiki/Wikidata:WikiProject_Music/Stats"
        )
        page.title.side_effect = lambda with_ns=True: (
            "Wikidata:WikiProject Music/Stats" if with_ns else "WikiProject Music/Stats"
        )
        page.site.siteinfo = {"sitename": "Wikidata"}
        page.namespace.return_value = namespace
        return page

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_derives_and_passes_browse_dimensions(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()

        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(self.processor, "make_stats_object_arguments_for_page"),
        ):
            self.processor.populate_registry()

        registry.record.assert_called_once_with(
            site_hostname="www.wikidata.org",
            page_id=42,
            page_url="https://www.wikidata.org/wiki/Wikidata:WikiProject_Music/Stats",
            page_title="Wikidata:WikiProject Music/Stats",
            site_name="Wikidata",
            namespace_canonical="Project",
            namespace_localized="Wikidata",
            root_page="WikiProject Music",
        )

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_skips_phantom_page_with_no_start_template(self, mock_registry_cls):
        """A page with no START template merely transcludes a dashboard: skip."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()

        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=NoStartTemplateException("no start"),
            ),
        ):
            self.processor.populate_registry()

        registry.record.assert_not_called()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_records_dashboard_missing_end_template(self, mock_registry_cls):
        """A page with a start template but no end template is a misconfigured
        dashboard — still recorded, not treated as a phantom."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()

        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=NoEndTemplateException("no end"),
            ),
        ):
            self.processor.populate_registry()

        registry.record.assert_called_once()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_records_misconfigured_dashboard(self, mock_registry_cls):
        """A dashboard with a bad config is still recorded."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()

        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=ConfigException("bad config"),
            ),
        ):
            self.processor.populate_registry()

        registry.record.assert_called_once()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_uses_short_lived_connection_per_dashboard(self, mock_registry_cls):
        """Each recorded dashboard gets its own registry (connection), so a
        long crawl never outlives ToolsDB's idle timeout."""
        page_a = self._dashboard_page()
        page_b = self._dashboard_page()

        with (
            patch.object(
                self.processor, "get_all_pages", return_value=[page_a, page_b]
            ),
            patch.object(self.processor, "make_stats_object_arguments_for_page"),
        ):
            self.processor.populate_registry()

        # One registry instantiation (= one connection) per recorded page.
        self.assertEqual(mock_registry_cls.call_count, 2)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_dashboard_returns_true_on_success(self, mock_registry_cls):
        self.assertTrue(self.processor._record_dashboard(self._dashboard_page()))

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_dashboard_returns_false_on_failure(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        registry.record.side_effect = Exception("db gone")
        self.assertFalse(self.processor._record_dashboard(self._dashboard_page()))

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_populate_registry_survives_a_failed_record(self, mock_registry_cls):
        """A failed record is swallowed; the crawl continues over all pages."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        # First page records fine, second fails.
        registry.record.side_effect = [None, Exception("db gone")]
        pages = [self._dashboard_page(), self._dashboard_page()]

        with (
            patch.object(self.processor, "get_all_pages", return_value=pages),
            patch.object(self.processor, "make_stats_object_arguments_for_page"),
        ):
            self.processor.populate_registry()  # must not raise

        self.assertEqual(registry.record.call_count, 2)


class TestSnapshotConfigurations(ProcessortTest):
    """snapshot_configurations records each dashboard's current config."""

    def _dashboard_page(self):
        namespace = MagicMock()
        namespace.canonical_name = "Project"
        namespace.custom_name = "Wikidata"
        page = MagicMock()
        page.site.hostname.return_value = "www.wikidata.org"
        page.pageid = 42
        page.full_url.return_value = "https://www.wikidata.org/wiki/Wikidata:Stats"
        page.title.side_effect = lambda with_ns=True: (
            "Wikidata:Stats" if with_ns else "Stats"
        )
        page.site.siteinfo = {"sitename": "Wikidata"}
        page.namespace.return_value = namespace
        return page

    def _facets(self):
        from ..config_facets import ConfigFacets

        return ConfigFacets(
            config_hash="h",
            grouping_predicate="wdt:P21",
            grouping_property="P21",
            grouping_type="item",
            grouping_threshold=20,
            higher_grouping=None,
            selector_sparql="wdt:P31 wd:Q5",
            selector_mentions=",P31,Q5,",
            row_totals=True,
            row_no_group=False,
            grouping_link_mode="link",
            explicit_groupings=None,
            columns=[],
        )

    def _parsed_config(self):
        # A real ParsedConfig -- the shape make_stats_object_arguments_for_page
        # actually returns (a frozen object, NOT a dict with "config_facets").
        from ..config import ParsedConfig
        from ..grouping import GroupingConfiguration, ItemGroupingType

        return ParsedConfig(
            selector_sparql="wdt:P31 wd:Q5",
            columns=(),
            grouping_configuration=GroupingConfiguration(
                predicate="wdt:P21", grouping_type=ItemGroupingType()
            ),
            sparql_query_engine=SparqlQueryEngine(),
        )

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_records_current_config_with_null_provenance(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        facets = self._facets()
        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                return_value=self._parsed_config(),
            ),
            patch(
                "integraality.pages_processor.build_config_facets",
                return_value=facets,
            ) as build,
        ):
            self.processor.snapshot_configurations()

        # Facets are built from the ParsedConfig, then recorded without
        # provenance (snapshot does not attribute authors).
        build.assert_called_once()
        registry.record_configuration.assert_called_once()
        args, kwargs = registry.record_configuration.call_args
        self.assertIs(args[1], facets)
        self.assertEqual(kwargs, {})

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_skips_non_dashboard(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=NoStartTemplateException("no start"),
            ),
        ):
            self.processor.snapshot_configurations()
        registry.record_configuration.assert_not_called()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_skips_unparseable_config(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=ConfigException("bad config"),
            ),
        ):
            self.processor.snapshot_configurations()
        registry.record_configuration.assert_not_called()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_survives_a_failed_record(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        registry.record_configuration.side_effect = Exception("db gone")
        page = self._dashboard_page()
        with (
            patch.object(self.processor, "get_all_pages", return_value=[page]),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                return_value=self._parsed_config(),
            ),
            patch(
                "integraality.pages_processor.build_config_facets",
                return_value=self._facets(),
            ),
        ):
            self.processor.snapshot_configurations()  # must not raise


class TestRunRecording(ProcessortTest):
    """process_page's run-recording helpers (dashboard_runs)."""

    def _dashboard_page(self):
        namespace = MagicMock()
        namespace.canonical_name = "Project"
        namespace.custom_name = "Wikidata"
        page = MagicMock()
        page.site.hostname.return_value = "www.wikidata.org"
        page.pageid = 42
        page.full_url.return_value = "https://www.wikidata.org/wiki/Wikidata:Stats"
        page.title.side_effect = lambda with_ns=True: (
            "Wikidata:Stats" if with_ns else "Stats"
        )
        page.site.siteinfo = {"sitename": "Wikidata"}
        page.namespace.return_value = namespace
        return page

    def _stats(self):
        stats = MagicMock()
        stats.get_sparql_engine_name.return_value = "Wikidata Query Service"
        stats.columns = {"P1": object(), "P2": object()}
        stats.get_entity_total.return_value = 39163
        return stats

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_ok_sends_expected_fields(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value

        report_groupings = [
            ItemGrouping(count=10, title="Q1"),
            ItemGrouping(count=4, title="Q2"),
            NoGroupGrouping(count=100),
            TotalsGrouping(count=175000, title=""),
        ]

        self.processor._record_run_ok(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=1.5,
            stats=self._stats(),
            groupings={"Q1": object(), "Q2": object(), "Q3": object()},
            report_groupings=report_groupings,
            revision_id=555,
        )

        registry.record_run.assert_called_once()
        _page_meta, run, _report_groupings = registry.record_run.call_args[0]
        self.assertEqual(run.status, "OK")
        # Derived/computed fields (the wiring's actual logic):
        self.assertEqual(run.duration_ms, 1500)  # 1.5s -> ms
        self.assertEqual(run.grouping_count, 3)  # len(groupings)
        self.assertEqual(run.column_count, 2)  # len(stats.columns)
        self.assertEqual(run.entity_total, 39163)  # via stats.get_entity_total
        counts = json.loads(run.grouping_counts)
        self.assertEqual(counts["Q1"], 10)
        self.assertEqual(counts["Q2"], 4)
        self.assertEqual(counts["None"], 100)  # NoGroupGrouping.MARKER
        self.assertEqual(counts[""], 175000)  # TotalsGrouping.MARKER
        # report_groupings is forwarded so the registry can insert cell rows.
        self.assertIs(_report_groupings, report_groupings)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_ok_stores_triggered_by(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        self.processor._record_run_ok(
            self._dashboard_page(),
            trigger_source="WEB",
            triggered_by="WikiUser",
            elapsed_time=1.0,
            stats=self._stats(),
            groupings={},
            report_groupings=[],
            revision_id=1,
        )
        _page_meta, run, _report_groupings = registry.record_run.call_args[0]
        self.assertEqual(run.triggered_by, "WikiUser")

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_stores_triggered_by(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        self.processor._record_run_fail(
            self._dashboard_page(),
            trigger_source="WEB",
            triggered_by="WikiUser",
            elapsed_time=0.2,
            exc=QueryTimeoutException("timeout", query="SELECT ?x"),
        )
        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.triggered_by, "WikiUser")

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_derives_category(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value

        self.processor._record_run_fail(
            self._dashboard_page(),
            trigger_source="WEB",
            elapsed_time=0.2,
            exc=QueryTimeoutException("timeout", query="SELECT ?x"),
        )

        registry.record_run.assert_called_once()
        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.status, "FAIL")
        self.assertEqual(run.error_category, "timeout")
        self.assertIn("timeout", run.error_detail)
        self.assertIsNone(run.revision_id)
        # No stats reached the failure site -> engine unknown.
        self.assertIsNone(run.sparql_engine)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_records_engine_when_known(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value

        self.processor._record_run_fail(
            self._dashboard_page(),
            trigger_source="WEB",
            elapsed_time=0.2,
            exc=QueryTimeoutException("timeout", query="SELECT ?x"),
            sparql_engine="Wikidata Query Service",
        )

        registry.record_run.assert_called_once()
        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.status, "FAIL")
        self.assertEqual(run.sparql_engine, "Wikidata Query Service")

    def test_make_stats_object_fills_run_context_engine(self):
        engine = MagicMock()
        engine.name = "QLever"
        config = ParsedConfig(
            selector_sparql="wdt:P31 wd:Q5",
            columns=(),
            grouping_configuration=GroupingConfiguration(
                predicate="wdt:P1", grouping_type=ItemGroupingType()
            ),
            sparql_query_engine=engine,
            grouping_link_mode="link",
        )
        run_context = RunContext()

        with (
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                return_value=config,
            ),
            patch("integraality.pages_processor.PropertyStatistics"),
        ):
            self.processor.make_stats_object_for_page(
                self._dashboard_page(), run_context=run_context
            )

        self.assertEqual(run_context.sparql_engine, "QLever")

    def test_make_stats_object_fills_run_context_before_build_failure(self):
        # Engine is captured even when PropertyStatistics(**config) later fails.
        engine = MagicMock()
        engine.name = "QLever"
        config = ParsedConfig(
            selector_sparql="wdt:P31 wd:Q5",
            columns=(),
            grouping_configuration=GroupingConfiguration(
                predicate="wdt:P1", grouping_type=ItemGroupingType()
            ),
            sparql_query_engine=engine,
            grouping_link_mode="link",
        )
        run_context = RunContext()

        with (
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                return_value=config,
            ),
            patch(
                "integraality.pages_processor.PropertyStatistics",
                side_effect=TypeError("bad params"),
            ),
            self.assertRaises(ConfigException),
        ):
            self.processor.make_stats_object_for_page(
                self._dashboard_page(), run_context=run_context
            )

        self.assertEqual(run_context.sparql_engine, "QLever")

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_logs_traceback(self, mock_registry_cls):
        # Failures must leave a stack trace in the log, not just the DB one-liner.
        with self.assertLogs("integraality.update", level="ERROR") as cm:
            try:
                raise ValueError("boom")
            except ValueError as exc:
                self.processor._record_run_fail(
                    self._dashboard_page(),
                    trigger_source="WEB",
                    elapsed_time=0.0,
                    exc=exc,
                )

        joined = "\n".join(cm.output)
        self.assertIn("Run failed for Wikidata:Stats", joined)
        self.assertIn("Traceback (most recent call last)", joined)
        self.assertIn("ValueError: boom", joined)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_unknown_exception_is_bug(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value

        self.processor._record_run_fail(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=0.1,
            exc=ValueError("boom"),
        )

        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.error_category, "error")

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_ok_threads_configuration_id(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        self.processor._record_run_ok(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=1.0,
            stats=self._stats(),
            groupings={},
            report_groupings=[],
            revision_id=1,
            configuration_id=99,
        )
        _page_meta, run, _report_groupings = registry.record_run.call_args[0]
        self.assertEqual(run.configuration_id, 99)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_fail_threads_configuration_id(self, mock_registry_cls):
        registry = mock_registry_cls.return_value.__enter__.return_value
        self.processor._record_run_fail(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=0.1,
            exc=ValueError("boom"),
            configuration_id=99,
        )
        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.configuration_id, 99)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_ok_is_best_effort(self, mock_registry_cls):
        """A recording failure must not propagate (never break the crawl)."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        registry.record_run.side_effect = Exception("db gone")

        # Should not raise.
        self.processor._record_run_ok(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=1.0,
            stats=self._stats(),
            groupings={},
            report_groupings=[],
            revision_id=1,
        )

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_configuration_passes_facets_and_provenance(self, mock_cls):
        """_record_configuration forwards facets + approximate provenance from
        the page head to the registry."""
        from ..config_facets import ConfigFacets

        registry = mock_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        facets = ConfigFacets(
            config_hash="h",
            grouping_predicate="wdt:P21",
            grouping_property="P21",
            grouping_type="item",
            grouping_threshold=20,
            higher_grouping=None,
            selector_sparql="wdt:P31 wd:Q5",
            selector_mentions=",P31,Q5,",
            row_totals=True,
            row_no_group=False,
            grouping_link_mode="link",
            explicit_groupings=None,
            columns=[],
        )

        self.processor._record_configuration(page, facets)

        registry.record_configuration.assert_called_once()
        _meta, passed_facets = registry.record_configuration.call_args[0]
        self.assertIs(passed_facets, facets)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_configuration_none_is_noop(self, mock_cls):
        config_id, prev_counts = self.processor._record_configuration(
            self._dashboard_page(), None
        )
        self.assertIsNone(config_id)
        self.assertIsNone(prev_counts)
        mock_cls.assert_not_called()

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_configuration_is_best_effort(self, mock_cls):
        from ..config_facets import ConfigFacets

        registry = mock_cls.return_value.__enter__.return_value
        registry.record_configuration.side_effect = Exception("db gone")
        facets = ConfigFacets(
            config_hash="h",
            grouping_predicate="wdt:P21",
            grouping_property="P21",
            grouping_type="item",
            grouping_threshold=20,
            higher_grouping=None,
            selector_sparql="wdt:P31 wd:Q5",
            selector_mentions=",P31,Q5,",
            row_totals=True,
            row_no_group=False,
            grouping_link_mode="link",
            explicit_groupings=None,
            columns=[],
        )
        # Should not raise; returns (None, None) on failure.
        config_id, prev_counts = self.processor._record_configuration(
            self._dashboard_page(), facets
        )
        self.assertIsNone(config_id)
        self.assertIsNone(prev_counts)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_record_run_ok_records_with_null_revision(self, mock_registry_cls):
        """A local write (LOCAL_WRITE_PATH) or null edit produces no oldid. The
        run still records, with revision_id=None -- OK runs are not required to
        carry a revision."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        self.processor._record_run_ok(
            self._dashboard_page(),
            trigger_source="CRON",
            elapsed_time=1.0,
            stats=self._stats(),
            groupings={},
            report_groupings=[],
            revision_id=None,
        )
        registry.record_run.assert_called_once()
        _page_meta, run, _report_groupings = registry.record_run.call_args[0]
        self.assertEqual(run.status, "OK")
        self.assertIsNone(run.revision_id)

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_process_page_records_fail_and_reraises(self, mock_registry_cls):
        """A real dashboard failure inside process_page is recorded as a FAIL
        run and re-raised (guards the try/except wiring, not just the helper)."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        exc = QueryException("boom", query="SELECT ?x")
        with (
            patch.object(self.processor, "make_stats_object_for_page", side_effect=exc),
            self.assertRaises(QueryException),
        ):
            self.processor.process_page(page, trigger_source="WEB")

        registry.record_run.assert_called_once()
        _page_meta, run = registry.record_run.call_args[0]
        self.assertEqual(run.status, "FAIL")

    @patch("integraality.pages_processor.DashboardRegistry")
    def test_process_page_does_not_record_non_dashboard(self, mock_registry_cls):
        """A page that is not a dashboard (no start template) must not record a
        run or touch the registry -- otherwise arbitrary /update URLs would
        create registry rows for any page."""
        registry = mock_registry_cls.return_value.__enter__.return_value
        page = self._dashboard_page()
        with (
            patch.object(
                self.processor,
                "make_stats_object_for_page",
                side_effect=NoStartTemplateException(),
            ),
            self.assertRaises(NoStartTemplateException),
        ):
            self.processor.process_page(page, trigger_source="WEB")

        registry.record_run.assert_not_called()


class WarmLabelCacheTest(ProcessortTest):
    """Tests for PagesProcessor._warm_label_cache."""

    def _facets(self, **kwargs):
        from ..config_facets import ColumnFacets, ConfigFacets

        defaults = {
            "config_hash": "h",
            "grouping_predicate": "wdt:P17",
            "grouping_property": "P17",
            "grouping_type": "item",
            "grouping_threshold": 20,
            "higher_grouping": None,
            "selector_sparql": "?item wdt:P31 wd:Q5 .",
            "selector_mentions": ",P31,Q5,",
            "row_totals": True,
            "row_no_group": False,
            "grouping_link_mode": "link",
            "explicit_groupings": None,
            "columns": [
                ColumnFacets(
                    position=0,
                    column_type="property",
                    raw_key="P18",
                    property_id="P18",
                ),
            ],
        }
        defaults.update(kwargs)
        return ConfigFacets(**defaults)

    @patch("integraality.pages_processor.warm_label_cache")
    def test_warm_called_with_ids_from_config_facets(self, mock_warm):
        self.processor._warm_label_cache(self._facets())
        ids = mock_warm.call_args[0][0]
        self.assertIn("P17", ids)
        self.assertIn("P18", ids)
        self.assertIn("P31", ids)
        self.assertIn("Q5", ids)

    @patch("integraality.pages_processor.warm_label_cache")
    def test_warm_noop_when_no_ids(self, mock_warm):
        # No P/Q ids anywhere in the facets → early return, warm not called.
        self.processor._warm_label_cache(
            self._facets(
                grouping_property=None,
                selector_mentions=None,
                columns=[],
            )
        )
        mock_warm.assert_not_called()

    @patch("integraality.pages_processor.warm_label_cache")
    def test_warm_failure_is_silent(self, mock_warm):
        mock_warm.side_effect = Exception("network error")
        # Should not raise.
        self.processor._warm_label_cache(self._facets())


class TestProcessOnePage(ProcessortTest):
    """process_one_page classifies transient failures, including those raised
    while lazily constructing the site (login/maxlag)."""

    def test_maxlag_during_site_construction_is_transient(self):
        import pywikibot

        with (
            patch(
                "integraality.pages_processor.pywikibot.Page",
                side_effect=pywikibot.exceptions.MaxlagTimeoutError("maxlag"),
            ),
            self.assertRaises(TransientServerException),
        ):
            self.processor.process_one_page("Some/Dashboard")

    def test_server_error_during_processing_is_transient(self):
        import pywikibot

        with (
            patch("integraality.pages_processor.pywikibot.Page"),
            patch.object(
                self.processor,
                "process_page",
                side_effect=pywikibot.exceptions.ServerError("boom"),
            ),
            self.assertRaises(TransientServerException),
        ):
            self.processor.process_one_page("Some/Dashboard")

    def test_maxlag_in_make_stats_object_for_page_title_is_transient(self):
        import pywikibot

        with (
            patch(
                "integraality.pages_processor.pywikibot.Page",
                side_effect=pywikibot.exceptions.MaxlagTimeoutError("maxlag"),
            ),
            self.assertRaises(TransientServerException),
        ):
            self.processor.make_stats_object_for_page_title("Some/Dashboard")

    def test_config_error_is_cached_and_avoids_second_wiki_fetch(self):
        err = NoStartTemplateException("no template")
        with (
            patch("integraality.pages_processor.pywikibot.Page"),
            patch.object(
                self.processor,
                "make_stats_object_arguments_for_page",
                side_effect=err,
            ),
            self.assertRaises(NoStartTemplateException),
        ):
            self.processor.make_stats_object_for_page_title("Some/Dashboard")

        # Second call: wiki fetch must NOT happen again (cache hit).
        with patch("integraality.pages_processor.pywikibot.Page") as mock_page2:
            with self.assertRaises(NoStartTemplateException):
                self.processor.make_stats_object_for_page_title("Some/Dashboard")
            mock_page2.assert_not_called()


class TestBuildPrevRankLookup(unittest.TestCase):
    _SPECIAL: typing.ClassVar[set] = {NoGroupGrouping.MARKER, TotalsGrouping.MARKER}

    def test_ranks_by_count_descending(self):
        result = _build_prev_rank_lookup(
            {"Q17": 90, "Q30": 85, "Q38": 55}, self._SPECIAL
        )
        self.assertEqual(result, {"Q17": 1, "Q30": 2, "Q38": 3})

    def test_ties_broken_by_key(self):
        result = _build_prev_rank_lookup({"Q30": 3, "Q17": 3, "Q38": 3}, self._SPECIAL)
        # Q17 < Q30 < Q38 alphabetically → ranks 1, 2, 3
        self.assertEqual(result, {"Q17": 1, "Q30": 2, "Q38": 3})

    def test_special_markers_excluded(self):
        result = _build_prev_rank_lookup(
            {"Q17": 90, NoGroupGrouping.MARKER: 5, TotalsGrouping.MARKER: 95},
            self._SPECIAL,
        )
        self.assertNotIn(NoGroupGrouping.MARKER, result)
        self.assertNotIn(TotalsGrouping.MARKER, result)
        self.assertEqual(result, {"Q17": 1})

    def test_empty_counts(self):
        self.assertEqual(_build_prev_rank_lookup({}, self._SPECIAL), {})


class TestComputeDiffs(unittest.TestCase):
    def setUp(self):
        fake_cache_client = fakeredis.FakeStrictRedis()
        self.processor = PagesProcessor(cache_client=fake_cache_client)

    def _make_report_groupings(self, items):
        groupings: list[Grouping] = [
            ItemGrouping(count=count, title=title) for title, count in items
        ]
        groupings.append(NoGroupGrouping(count=10))
        groupings.append(TotalsGrouping(count=sum(c for _, c in items) + 10))
        return groupings

    def test_rank_recomputed_from_current_order(self):
        report_groupings = self._make_report_groupings(
            [("Q17", 100), ("Q30", 80), ("Q38", 60)]
        )
        prev_counts = {"Q17": 90, "Q30": 85, "Q38": 55}
        count_diffs, rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        self.assertEqual(count_diffs["Q17"], 10)
        self.assertEqual(count_diffs["Q30"], -5)
        self.assertEqual(count_diffs["Q38"], 5)
        # Q17=90, Q30=85, Q38=55 → prev ranks: Q17=1, Q30=2, Q38=3
        self.assertEqual(rank_diffs["Q17"], (1, 1))
        self.assertEqual(rank_diffs["Q30"], (2, 2))
        self.assertEqual(rank_diffs["Q38"], (3, 3))

    def test_special_markers_excluded_from_rank_diffs(self):
        report_groupings = self._make_report_groupings([("Q17", 100)])
        prev_counts = {"Q17": 90, NoGroupGrouping.MARKER: 5, TotalsGrouping.MARKER: 95}
        _count_diffs, rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        self.assertNotIn(NoGroupGrouping.MARKER, rank_diffs)
        self.assertNotIn(TotalsGrouping.MARKER, rank_diffs)
        self.assertIn("Q17", rank_diffs)

    def test_disappeared_entries_not_in_rank_diffs(self):
        report_groupings = self._make_report_groupings([("Q17", 100)])
        prev_counts = {"Q17": 90, "Q30": 80}
        count_diffs, rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        self.assertNotIn("Q30", rank_diffs)
        self.assertNotIn("Q30", count_diffs)

    def test_new_entry_has_none_prev_rank_and_count_as_delta(self):
        report_groupings = self._make_report_groupings([("Q17", 100), ("Q38", 60)])
        prev_counts = {"Q17": 90}
        count_diffs, rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        curr_rank, prev_rank = rank_diffs["Q38"]
        self.assertEqual(curr_rank, 2)
        self.assertIsNone(prev_rank)
        self.assertEqual(count_diffs["Q38"], 60)

    def test_none_prev_counts_returns_empty_dicts(self):
        report_groupings = self._make_report_groupings([("Q17", 100)])
        count_diffs, rank_diffs = self.processor._compute_diffs(report_groupings, None)
        self.assertEqual(count_diffs, {})
        self.assertEqual(rank_diffs, {})

    def test_totals_delta_included_in_count_diffs(self):
        report_groupings = self._make_report_groupings([("Q17", 100), ("Q30", 80)])
        # TotalsGrouping count = 100 + 80 + 10 (NoGroup) = 190
        prev_counts = {
            "Q17": 90,
            "Q30": 75,
            NoGroupGrouping.MARKER: 10,
            TotalsGrouping.MARKER: 175,
        }
        count_diffs, rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        self.assertEqual(count_diffs[TotalsGrouping.MARKER], 15)
        self.assertNotIn(TotalsGrouping.MARKER, rank_diffs)

    def test_totals_delta_absent_when_no_prev_total(self):
        report_groupings = self._make_report_groupings([("Q17", 100)])
        prev_counts = {"Q17": 90}
        count_diffs, _rank_diffs = self.processor._compute_diffs(
            report_groupings, prev_counts
        )
        self.assertNotIn(TotalsGrouping.MARKER, count_diffs)

    def test_totals_delta_absent_when_no_totals_row(self):
        groupings = [ItemGrouping(count=100, title="Q17")]  # no TotalsGrouping
        prev_counts = {"Q17": 90, TotalsGrouping.MARKER: 90}
        count_diffs, _rank_diffs = self.processor._compute_diffs(groupings, prev_counts)
        self.assertNotIn(TotalsGrouping.MARKER, count_diffs)
