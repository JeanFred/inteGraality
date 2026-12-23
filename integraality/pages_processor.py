"""Orchestration — reads wiki pages, triggers updates."""

import json
import logging
import os
import re
from dataclasses import dataclass
from time import perf_counter

import mwparserfromhell
import pywikibot
import pywikibot.config
from redis import StrictRedis

from .cache import RedisCache, redis_host
from .column_source import ColumnSourceException, ColumnSourceResolver
from .config_assembler import PARAM_RENAMES, ConfigAssembler, ConfigAssemblyException
from .config_facets import build_config_facets
from .dashboard_registry import DashboardRegistry, RunResult
from .error_category import ErrorCategory
from .grouping import EmptyGroupingException, UnsupportedGroupingConfigurationException
from .grouping_page_creator import GroupingPageCreator
from .label_resolver import is_entity_id, warm_label_cache
from .line import NoGroupGrouping, TotalsGrouping
from .page_saving import save_to_wiki_or_local
from .property_statistics import PropertyStatistics
from .sparql_utils import QueryException

logger = logging.getLogger("integraality.update")


@dataclass
class RunContext:
    """Values learned while processing a page, needed if it later fails."""

    sparql_engine: str | None = None
    configuration_id: int | None = None


class ProcessingException(Exception):
    error_category = ErrorCategory.CONFIG


class ConfigException(ProcessingException):
    pass


class NoEndTemplateException(ProcessingException):
    pass


class NoStartTemplateException(ProcessingException):
    pass


class TransientServerException(Exception):
    """Exception for temporary server issues that may resolve on retry."""

    error_category = ErrorCategory.TRANSIENT


class UnsupportedWikiException(ConfigException):
    """The target URL is not a Wikimedia wiki (mistake or SSRF/proxy abuse)."""


# Exact SERVERNAME values of supported wikis. Static allowlist:
# a security boundary that must run at request entry with no I/O.
# Widen deliberately when adding support for a new wiki.
ALLOWED_WIKI_HOSTS = frozenset(
    {
        "www.wikidata.org",
        "commons.wikimedia.org",
        "meta.wikimedia.org",
    }
)


def validate_wiki_url(url):
    """Return the wiki host, or raise UnsupportedWikiException for a bad URL."""
    from urllib.parse import urlparse

    if isinstance(url, bytes):
        url = url.decode("utf-8", "replace")
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise UnsupportedWikiException(f"Unsupported URL scheme: {url!r}")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_WIKI_HOSTS:
        raise UnsupportedWikiException(f"Not a supported wiki URL: {url!r}")
    return host


def resolve_wiki(wiki=None, url=None):
    """Return (hostname, base_url) from wiki=<hostname>.

    Validates the host against ALLOWED_WIKI_HOSTS.
    Raises UnsupportedWikiException if the host is missing, invalid, or not allowed.
    """
    if wiki is not None:
        host = (wiki or "").strip().lower()
        if host not in ALLOWED_WIKI_HOSTS:
            raise UnsupportedWikiException(f"Not a supported wiki: {wiki!r}")
        return host, f"https://{host}/wiki/"
    if url is not None:
        raise UnsupportedWikiException(
            "The url= parameter is no longer supported — use wiki=<hostname> instead"
        )
    raise UnsupportedWikiException("No wiki parameter provided")


def _build_prev_rank_lookup(prev_counts, special_markers):
    """Return {grouping_key: 1-based rank} from a previous run's counts dict.

    Ranks regular groupings (excluding special_markers) by (-count, key) —
    same tiebreaker as prepare_report_groupings, so ranks are stable across
    runs even when multiple groupings share the same count.
    """
    keys = [
        k
        for k in sorted(prev_counts, key=lambda k: (-prev_counts[k], k))
        if k not in special_markers
    ]
    return {k: i + 1 for i, k in enumerate(keys)}


class PagesProcessor:
    def __init__(self, url="https://www.wikidata.org/wiki/", cache_client=None):
        validate_wiki_url(url)
        self.url = url
        self._site = None
        self.template_name = "Property dashboard"
        self.end_template_name = "Property dashboard end"
        self.summary = "Update property usage stats"

        self.outputs = []
        self.config_assembler = ConfigAssembler(site_url=url)

        if not cache_client:
            cache_client = StrictRedis(host=redis_host(), decode_responses=False)
        self.cache = RedisCache(cache_client=cache_client)

    @property
    def site(self):
        if self._site is None:
            self._site = pywikibot.Site(url=self.url)
        return self._site

    @staticmethod
    def _site_code_from_url(url):
        """Derive a stable site identifier from a wiki URL."""
        from urllib.parse import urlparse

        if isinstance(url, bytes):
            url = url.decode("utf-8", "replace")
        return urlparse(url).netloc

    def make_cache_key(self, page_title):
        return ":".join([self._site_code_from_url(self.url), page_title]).replace(
            " ", "_"
        )

    def get_all_pages(self, limit=None):
        template = pywikibot.Page(self.site, self.template_name, ns=10)
        return template.getReferences(only_template_inclusion=True, total=limit)

    def make_stats_object_arguments_for_page(self, page):
        all_templates_with_params = page.templatesWithParams()

        if self.template_name not in [
            template.title(with_ns=False) for (template, _) in all_templates_with_params
        ]:
            msg = (
                f"No start template '{self.template_name}' found."
                "The likely explanation is that inteGraality was invoked from a page that transcludes the page with the template. "
                "Please invoke inteGraality directly from the page with the template."
            )
            raise NoStartTemplateException(msg)

        if self.end_template_name not in [
            template.title(with_ns=False) for (template, _) in all_templates_with_params
        ]:
            raise NoEndTemplateException(
                f"No end template '{self.end_template_name}' provided"
            )

        start_templates_with_params = [
            (template, params)
            for (template, params) in all_templates_with_params
            if template.title(with_ns=False) == self.template_name
        ]

        if len(start_templates_with_params) > 1:
            logger.warning("More than one template on the page %s", page.title())

        (_template, params) = start_templates_with_params[0]
        parsed_config = self.config_assembler.parse_config_from_params(params)
        try:
            config = self.config_assembler.parse_config(parsed_config)
        except ConfigAssemblyException as e:
            raise ConfigException(e) from e
        # Resolve the grouping type and expand any "Pxxx(Qyyy)" column sources
        # into concrete columns before caching, so a cache hit (and
        # PropertyStatistics) sees a resolved type and a plain column list with
        # no live query. Items live on the Wikidata repo even for Commons
        # dashboards.
        resolver = ColumnSourceResolver(repo=self.site.data_repository())
        try:
            config = config.resolved(resolver)
        except ColumnSourceException as e:
            raise ConfigException(e) from e
        key = self.make_cache_key(page.title())
        self.cache.set_cache_value(key, config)
        return config

    def make_stats_object_for_page(self, page, run_context):
        config = self.make_stats_object_arguments_for_page(page)
        # Record the engine as soon as config resolves it, so a failure in
        # PropertyStatistics still carries the engine.
        engine = config.sparql_query_engine
        if engine is not None:
            run_context.sparql_engine = engine.name
        # The persistable config facets are derived from the (frozen) config on
        # demand -- the run path records them, read-only callers ignore them.
        config_facets = build_config_facets(config)
        try:
            stats = PropertyStatistics(**config.stats_kwargs())
        except TypeError:
            raise ConfigException("The template parameters are incorrect.")
        except UnsupportedGroupingConfigurationException as e:
            raise ConfigException(e) from e
        return stats, config.grouping_link_mode, config_facets

    def process_page(self, page, trigger_source="CRON", triggered_by=None):
        start_time = perf_counter()
        run_context = RunContext()
        try:
            logger.debug("Invalidating cache key for %s", page.title())
            self.cache.invalidate(self.make_cache_key(page.title()))
            logger.info("Parsing page configuration...")
            stats, grouping_link_mode, config_facets = self.make_stats_object_for_page(
                page, run_context=run_context
            )
            # Record the config and fetch previous counts in a single registry
            # context before running SPARQL, so we don't hold a DB connection
            # across the slow query work.
            run_context.configuration_id, prev_counts = self._record_configuration(
                page, config_facets
            )
            groupings = stats.retrieve_data()
            report_groupings = stats.prepare_report_groupings(groupings)
            count_diffs, rank_diffs = self._compute_diffs(report_groupings, prev_counts)
            formatter = stats.build_formatter(
                count_diffs=count_diffs, rank_diffs=rank_diffs
            )
            output = formatter.format_report(report_groupings)
            elapsed_time = perf_counter() - start_time
            new_text = self.replace_in_page(output, page.get())
            new_text = self.migrate_template_params(new_text)
            summary = (
                self.summary
                + f" using {stats.get_sparql_engine_name()} ({int(elapsed_time)}s)"
            )
            logger.info(
                "Saving to wiki...", extra={"step_key": "save", "wikitext": output}
            )
            revision_id = save_to_wiki_or_local(page, summary, new_text)
            revision_url = (
                page.site.base_url(f"/wiki/Special:Diff/{revision_id}")
                if revision_id
                else None
            )
            logger.info(
                "Saved to wiki (revision_id=%s)",
                revision_id,
                extra={"phase": "end", "step_key": "save", "url": revision_url},
            )

            self._record_run_ok(
                page,
                trigger_source=trigger_source,
                triggered_by=triggered_by,
                elapsed_time=elapsed_time,
                stats=stats,
                groupings=groupings,
                report_groupings=report_groupings,
                revision_id=revision_id,
                configuration_id=run_context.configuration_id,
            )

            self._warm_label_cache(config_facets)

            if grouping_link_mode == "create":
                logger.info(
                    "Creating grouping pages...", extra={"step_key": "page_creation"}
                )
                creator = GroupingPageCreator(
                    site=self.site,
                    selector_sparql=stats.selector_sparql,
                    grouping_predicate=stats.grouping_configuration.get_predicate(),
                    columns=stats.columns,
                    page_title=page.title(),
                )
                created = creator.create_pages(groupings.values())
                logger.info(
                    f"Created {created} grouping page{'' if created == 1 else 's'}",
                    extra={"phase": "end", "step_key": "page_creation"},
                )

            return elapsed_time
        except (NoStartTemplateException, NoEndTemplateException):
            # The page is not a dashboard (no template). Do not record a run or
            # touch the registry -- otherwise any URL passed to /update would
            # create dashboard/registry rows for an arbitrary page.
            raise
        except Exception as e:
            # A real dashboard failed (query/config/etc.): record the FAIL run,
            # then re-raise so the outer per-page handler still logs and skips.
            self._record_run_fail(
                page,
                trigger_source=trigger_source,
                triggered_by=triggered_by,
                elapsed_time=perf_counter() - start_time,
                exc=e,
                sparql_engine=run_context.sparql_engine,
                configuration_id=run_context.configuration_id,
            )
            raise

    def _compute_diffs(self, report_groupings, prev_counts):
        """Compute count_diffs and rank_diffs from prev_counts.

        prev_counts: {grouping_key: count} from the previous run, or None.
        Returns (count_diffs, rank_diffs) — both empty dicts when prev_counts
        is None (no comparable prior run).

        count_diffs: {grouping_key: int delta}
        rank_diffs:  {grouping_key: (curr_rank, prev_rank_or_None)}
          prev_rank is None for groupings not present in the previous run (★).
        """
        if prev_counts is None:
            return {}, {}

        special_markers = {NoGroupGrouping.MARKER, TotalsGrouping.MARKER}
        regular = sorted(
            (g for g in report_groupings if g.get_key() not in special_markers),
            key=lambda g: (-g.count, g.get_key()),
        )
        prev_rank_lookup = _build_prev_rank_lookup(prev_counts, special_markers)

        count_diffs = {}
        rank_diffs = {}
        for curr_rank, grouping in enumerate(regular, start=1):
            key = grouping.get_key()
            prev_count = prev_counts.get(key)
            if prev_count is not None:
                count_diffs[key] = grouping.count - prev_count
            else:
                count_diffs[key] = grouping.count
            rank_diffs[key] = (curr_rank, prev_rank_lookup.get(key))

        totals_key = TotalsGrouping.MARKER
        prev_total = prev_counts.get(totals_key)
        totals_grouping = next(
            (g for g in report_groupings if g.get_key() == totals_key), None
        )
        # Unlike regular groupings, we don't treat a missing prev_total as a
        # delta equal to the full count: showing the full population as a
        # "new" delta would be misleading on a first run or config change.
        if totals_grouping is not None and prev_total is not None:
            count_diffs[totals_key] = totals_grouping.count - prev_total

        return count_diffs, rank_diffs

    def _record_configuration(self, page, config_facets):
        """Record the assembled config and fetch previous counts in one DB context.

        Returns (config_id, prev_counts). config_id is None when config_facets
        is None or the write fails. prev_counts is None when there is no
        comparable prior run. Best-effort: on any failure returns (None, None).

        When config_facets is None, skips the DB entirely: get_previous_grouping_counts
        requires a config_id and would return None immediately anyway.
        """
        if config_facets is None:
            return None, None
        rev_id, introduced_at, author = self._approximate_provenance(page)
        try:
            with DashboardRegistry() as registry:
                config_id = registry.record_configuration(
                    self._dashboard_metadata(page),
                    config_facets,
                    introduced_by_rev_id=rev_id,
                    introduced_at=introduced_at,
                    author=author,
                )
                prev_counts = registry.get_previous_grouping_counts(
                    page.site.hostname(), page.title(), config_id
                )
                return config_id, prev_counts
        except Exception as e:
            logger.warning("Failed to record configuration for %s: %s", page.title(), e)
            return None, None

    @staticmethod
    def _approximate_provenance(page):
        """Best-effort (rev_id, introduced_at, author) from the page head."""
        rev_id = getattr(page, "latest_revision_id", None)
        revision = getattr(page, "latest_revision", None)
        author = getattr(revision, "user", None)
        timestamp = getattr(revision, "timestamp", None)
        introduced_at = timestamp.strftime("%Y-%m-%d %H:%M:%S") if timestamp else None
        return rev_id, introduced_at, author

    def _record_run_ok(
        self,
        page,
        trigger_source,
        elapsed_time,
        stats,
        groupings,
        report_groupings,
        revision_id,
        configuration_id=None,
        triggered_by=None,
    ):
        """Record a successful run. Best-effort: never break the crawl."""
        run = RunResult.ok(
            revision_id=revision_id,
            trigger_source=trigger_source,
            triggered_by=triggered_by,
            duration_ms=int(elapsed_time * 1000),
            sparql_engine=stats.get_sparql_engine_name(),
            entity_total=stats.get_entity_total(report_groupings),
            grouping_count=len(groupings),
            column_count=len(stats.columns),
            grouping_counts=json.dumps(
                {g.get_key(): g.count for g in report_groupings}
            ),
            configuration_id=configuration_id,
        )
        try:
            with DashboardRegistry() as registry:
                registry.record_run(
                    self._dashboard_metadata(page), run, report_groupings
                )
        except Exception as e:
            logger.warning("Failed to record run for %s: %s", page.title(), e)

    def _warm_label_cache(self, config_facets):
        """Populate the Redis label cache for P/Q ids in config_facets."""
        ids = set()
        if config_facets.grouping_property:
            ids.add(config_facets.grouping_property)
        for col in config_facets.columns:
            for attr in ("property_id", "qualifier_id", "source_item"):
                val = getattr(col, attr, None)
                if val and is_entity_id(val):
                    ids.add(val)
        mentions = (config_facets.selector_mentions or "").strip(",").split(",")
        ids.update(m for m in mentions if m and is_entity_id(m))
        if not ids:
            return
        try:
            logger.info(
                "Warming label cache for %d id(s)...",
                len(ids),
                extra={"step_key": "label_cache"},
            )
            warm_label_cache(ids, repo=self.site.data_repository(), cache=self.cache)
            logger.info(
                "Label cache warmed (%d id(s))",
                len(ids),
                extra={"phase": "end", "step_key": "label_cache"},
            )
        except Exception as e:
            logger.debug("Label cache warming failed: %s", e)

    def _record_run_fail(
        self,
        page,
        trigger_source,
        elapsed_time,
        exc,
        sparql_engine=None,
        configuration_id=None,
        triggered_by=None,
    ):
        """Record a failed run. Best-effort: never mask the original error."""
        category = getattr(exc, "error_category", None)
        # Full traceback here (both WEB and CRON reach this) -- the DB only keeps
        # a truncated one-liner.
        logger.exception(
            "Run failed for %s [%s]: %s",
            page.title(),
            category.value if category else ErrorCategory.ERROR.value,
            exc,
        )
        run = RunResult.fail(
            error_category=category.value if category else ErrorCategory.ERROR.value,
            trigger_source=trigger_source,
            triggered_by=triggered_by,
            duration_ms=int(elapsed_time * 1000),
            error_detail=str(exc)[:2000],
            sparql_engine=sparql_engine,
            configuration_id=configuration_id,
        )
        try:
            with DashboardRegistry() as registry:
                registry.record_run(self._dashboard_metadata(page), run)
        except Exception as e:
            logger.warning("Failed to record failed run for %s: %s", page.title(), e)

    def replace_in_page(self, output, page_text):
        regex_text = f"({{{{{self.template_name}.*?(?<!{{{{!)}}}}).*?({{{{{self.end_template_name}}}}})"
        regex = re.compile(regex_text, re.MULTILINE | re.DOTALL)
        new_text = re.sub(regex, rf"\1\n{output}\n\2", page_text, count=1)
        return new_text

    def migrate_template_params(self, page_text):
        """Rename deprecated template parameter names within the start template."""
        code = mwparserfromhell.parse(page_text)
        for template in code.filter_templates():
            if template.name.matches(self.template_name):
                for old, new in PARAM_RENAMES.items():
                    if template.has(old):
                        if template.has(new):
                            template.remove(old)
                        else:
                            template.get(old).name = new
        return str(code)

    @staticmethod
    def _dashboard_metadata(page):
        """Derive the registry fields from a live pywikibot page."""
        namespace = page.namespace()
        return {
            "site_hostname": page.site.hostname(),
            "page_id": page.pageid,
            "page_url": page.full_url(),
            "page_title": page.title(),
            "site_name": page.site.siteinfo["sitename"],
            "namespace_canonical": namespace.canonical_name,
            "namespace_localized": namespace.custom_name,
            "root_page": page.title(with_ns=False).split("/", 1)[0],
        }

    def _record_dashboard(self, page):
        """Record a dashboard in the registry, keyed on its stable page_id.

        Returns True if recorded, False if the write failed.
        """
        try:
            with DashboardRegistry() as registry:
                registry.record(**self._dashboard_metadata(page))
            return True
        except Exception as e:
            logger.warning("Failed to record dashboard %s: %s", page.title(), e)
            return False

    def warm_cache(self, limit=None):
        """Populate the Redis cache for all dashboard pages without running queries."""
        logger.info("Warming cache for pages on site %s", self.site.sitename)
        for page in self.get_all_pages(limit=limit):
            try:
                self.make_stats_object_arguments_for_page(page)
                logger.info("Cached config for %s", page.title())
            except (NoStartTemplateException, NoEndTemplateException, ConfigException):
                logger.warning("Skipping %s", page.title())
            except Exception as e:
                logger.warning("Error caching %s: %s", page.title(), e)

    def populate_registry(self, limit=None):
        """Record all dashboard pages in the registry without running queries."""
        logger.info("Populating registry for pages on site %s", self.site.sitename)
        count = 0
        skipped = 0
        for page in self.get_all_pages(limit=limit):
            try:
                self.make_stats_object_arguments_for_page(page)
            except NoStartTemplateException:
                logger.info("Skipping non-dashboard page %s", page.title())
                skipped += 1
                continue
            except Exception as e:
                logger.info("Recording misconfigured dashboard %s: %s", page.title(), e)
            if self._record_dashboard(page):
                count += 1
        logger.info(
            "Registered %d dashboards (skipped %d non-dashboards)", count, skipped
        )

    def snapshot_configurations(self, limit=None):
        """Record every dashboard's CURRENT config in one pass (no history).

        Parses each page's current template and records its config facets with
        NULL provenance (author attribution is the backfiller's job). Gives the
        "how many dashboards use feature X today" adoption baseline. Best-effort.
        """
        logger.info("Snapshotting configurations on site %s", self.site.sitename)
        recorded = 0
        skipped = 0
        for page in self.get_all_pages(limit=limit):
            try:
                config = self.make_stats_object_arguments_for_page(page)
            except NoStartTemplateException:
                logger.info("Skipping non-dashboard page %s", page.title())
                skipped += 1
                continue
            except Exception as e:
                logger.info("Skipping unparseable dashboard %s: %s", page.title(), e)
                continue
            if not self._record_dashboard(page):
                continue
            config_facets = build_config_facets(config)
            try:
                with DashboardRegistry() as registry:
                    registry.record_configuration(
                        self._dashboard_metadata(page), config_facets
                    )
                recorded += 1
            except Exception as e:
                logger.warning(
                    "Failed to snapshot configuration for %s: %s", page.title(), e
                )
        logger.info(
            "Snapshotted %d configurations (skipped %d non-dashboards)",
            recorded,
            skipped,
        )

    def process_all(self, limit=None):
        self.summary = "Weekly update of property usage stats"
        logger.info("Processing pages on site %s", self.site.sitename)
        for page in self.get_all_pages(limit=limit):
            logger.info("Processing page %s", page.title())
            try:
                self.process_page(page)
            except NoStartTemplateException:
                logger.warning("No start template on page %s, skipping", page.title())
            except NoEndTemplateException:
                logger.warning("No end template on page %s, skipping", page.title())
            except ConfigException:
                logger.warning("Bad configuration on page %s, skipping", page.title())
            except EmptyGroupingException:
                logger.warning(
                    "No groupings on page %s (selector/predicate matches nothing), "
                    "skipping",
                    page.title(),
                )
            except QueryException:
                logger.warning(
                    "A SPARQL query went wrong on page %s, skipping", page.title()
                )
            except UnsupportedGroupingConfigurationException:
                logger.warning(
                    "Unsupported grouping configuration on page %s, skipping",
                    page.title(),
                )
            except (
                pywikibot.exceptions.ApiTimeoutError,
                pywikibot.exceptions.ServerError,
                pywikibot.exceptions.OtherPageSaveError,
                pywikibot.exceptions.PageSaveRelatedError,
            ) as e:
                logger.warning(
                    "Temporary server issue with page %s: %s. Will retry later.",
                    page.title(),
                    e,
                )
            except Exception as e:
                logger.error("Unknown error with page %s: %s", page.title(), e)

    def process_one_page(self, page_title, triggered_by=None):
        logger.info("Processing page %s", page_title)
        try:
            page = pywikibot.Page(self.site, page_title)
            pywikibot.config.max_retries = 5  # ty: ignore[invalid-assignment]
            maxlag = int(os.environ.get("WRITE_MAXLAG", "30"))
            pywikibot.config.write_maxlag = maxlag  # ty: ignore[invalid-assignment]
            return self.process_page(
                page, trigger_source="WEB", triggered_by=triggered_by
            )
        except (
            pywikibot.exceptions.ApiTimeoutError,
            pywikibot.exceptions.ServerError,
            pywikibot.exceptions.OtherPageSaveError,
            pywikibot.exceptions.PageSaveRelatedError,
        ) as e:
            raise TransientServerException(
                f"Temporary server issue: {e}. Please try again later."
            ) from e

    def make_stats_object_for_page_title(self, page_title):
        key = self.make_cache_key(page_title)
        result = self.cache.get_cache_value(key)
        if isinstance(result, ProcessingException):
            raise result
        if not result:
            logger.info("No result in cache for %s, computing...", key)
            try:
                page = pywikibot.Page(self.site, page_title)
            except (
                pywikibot.exceptions.ApiTimeoutError,
                pywikibot.exceptions.ServerError,
            ) as e:
                raise TransientServerException(
                    f"Temporary server issue: {e}. Please try again later."
                ) from e
            try:
                result = self.make_stats_object_arguments_for_page(page)
            except ProcessingException as e:
                # shortcut: broken-config pages skip the wiki fetch on retries.
                # /update invalidates this key, so TTL reset is not needed.
                self.cache.set_cache_value(key, e)
                raise
        try:
            return PropertyStatistics(**result.stats_kwargs())
        except TypeError:
            raise ConfigException("The template parameters are incorrect.")
        except UnsupportedGroupingConfigurationException as e:
            raise ConfigException(e) from e


def args_parser():
    import argparse

    parser = argparse.ArgumentParser(description="Update Property dashboards on a wiki")
    parser.add_argument(
        "url",
        nargs="?",
        help="the URL of the wiki to update",
        default="https://www.wikidata.org/wiki/",
    )
    parser.add_argument(
        "--page",
        help="process a single page by title (instead of all pages)",
    )
    parser.add_argument(
        "--warm-cache-only",
        action="store_true",
        help="only populate the cache, don't run queries or update pages",
    )
    parser.add_argument(
        "--populate-registry",
        action="store_true",
        help="record all dashboard pages in the registry (no SPARQL queries)",
    )
    parser.add_argument(
        "--snapshot-configurations",
        action="store_true",
        help="record every dashboard's current config (one-shot, no history)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="process at most N dashboards (applies to all batch modes)",
    )
    return parser.parse_args()


def main():
    """
    Main function. Bot does all the work.
    """
    logging.basicConfig(level=logging.INFO)
    args = args_parser()
    processor = PagesProcessor(url=args.url)
    if args.warm_cache_only:
        processor.warm_cache(limit=args.limit)
    elif args.populate_registry:
        processor.populate_registry(limit=args.limit)
    elif args.snapshot_configurations:
        processor.snapshot_configurations(limit=args.limit)
    elif args.page:
        processor.process_one_page(args.page)
    else:
        processor.process_all(limit=args.limit)


if __name__ == "__main__":
    main()
