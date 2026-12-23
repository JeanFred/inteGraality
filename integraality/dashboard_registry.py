"""Registry for dashboard metadata — write during bot runs, read for /browse."""

import datetime
import json
import logging
from dataclasses import dataclass

from .db import ensure_schema, get_connection
from .line import NoGroupGrouping, TotalsGrouping

logger = logging.getLogger(__name__)

# How many recent runs the /dashboards health strip shows per dashboard.
RECENT_RUNS_STRIP_SIZE = 12
# Consecutive failures at/above which a dashboard is "chronically" broken
# (strong tint) rather than a possibly-transient blip (light tint).
CHRONIC_FAILURE_THRESHOLD = 3

# The latest *successful* run per dashboard, as a subquery aliased "latest"
# (rn = 1 is the newest OK run). Landing-page reads use this so a dashboard
# reflects its last known-good result, and a failed newest run neither zeroes
# its coverage nor surfaces it as "recently updated". Shared by summary() and
# list_recently_updated() to keep the "latest good run" definition singular.
_LATEST_SUCCESSFUL_RUN = """\
    SELECT
        dashboard_id, finished_at, entity_total, grouping_count, column_count,
        ROW_NUMBER() OVER (
            PARTITION BY dashboard_id
            ORDER BY finished_at DESC, id DESC
        ) AS rn
    FROM dashboard_runs
    WHERE status = 'OK'
"""


def _latest_config_order(alias=""):
    """ORDER BY terms ranking one dashboard's configs newest-first (NULL
    introduced_at last, NOT by id: the backfiller can insert an older config
    with a higher id). Shared by the _LATEST_CONFIG CTE and
    get_latest_configuration (which needs the alias prefix: `id` is ambiguous
    across its joins) so the two can't drift. Built from literals only — never
    request data."""
    p = f"{alias}." if alias else ""
    return f"{p}introduced_at IS NULL, {p}introduced_at DESC, {p}id DESC"


# Latest config row per dashboard (rn = 1); see _latest_config_order for the
# ranking. No supporting index; fine at a few hundred dashboards, else maintain
# a latest_configuration_id pointer instead of re-ranking every call.
_LATEST_CONFIG = f"""\
    SELECT
        id, dashboard_id, config_hash, author, introduced_at,
        grouping_predicate, grouping_property, grouping_type,
        selector_mentions, explicit_groupings,
        ROW_NUMBER() OVER (
            PARTITION BY dashboard_id
            ORDER BY {_latest_config_order()}
        ) AS rn
    FROM dashboard_configurations
"""


@dataclass(frozen=True)
class RunResult:
    """One completed run, as recorded in dashboard_runs.

    Write-once value holder; build via ``RunResult.ok(...)`` / ``.fail(...)``,
    whose required args enforce the schema invariants at the call site.
    """

    status: str | None = None
    trigger_source: str | None = None
    triggered_by: str | None = None
    duration_ms: int | None = None
    sparql_engine: str | None = None
    error_category: str | None = None
    error_detail: str | None = None
    revision_id: int | None = None
    entity_total: int | None = None
    grouping_count: int | None = None
    column_count: int | None = None
    grouping_counts: str | None = None
    configuration_id: int | None = None

    @classmethod
    def ok(
        cls,
        *,
        revision_id,
        trigger_source,
        triggered_by=None,
        duration_ms,
        sparql_engine,
        entity_total,
        grouping_count,
        column_count,
        grouping_counts=None,
        configuration_id=None,
    ):
        """A successful run (``revision_id`` may be None: no oldid produced)."""
        return cls(
            status="OK",
            revision_id=revision_id,
            trigger_source=trigger_source,
            triggered_by=triggered_by,
            duration_ms=duration_ms,
            sparql_engine=sparql_engine,
            entity_total=entity_total,
            grouping_count=grouping_count,
            column_count=column_count,
            grouping_counts=grouping_counts,
            configuration_id=configuration_id,
        )

    @classmethod
    def fail(
        cls,
        *,
        error_category,
        trigger_source,
        triggered_by=None,
        duration_ms,
        error_detail=None,
        sparql_engine=None,
        configuration_id=None,
    ):
        """A failed run. ``error_category`` is required (FAIL => category)."""
        return cls(
            status="FAIL",
            error_category=error_category,
            trigger_source=trigger_source,
            triggered_by=triggered_by,
            duration_ms=duration_ms,
            error_detail=error_detail,
            sparql_engine=sparql_engine,
            configuration_id=configuration_id,
        )


# Helpers for reading values out of the grouping_counts JSON blob stored per
# run. They live here for proximity to the registry reads, but have no registry
# coupling — pure blob parsing.
_SPECIAL_KEYS = {NoGroupGrouping.MARKER, TotalsGrouping.MARKER}


def grouping_counts_to_entity_sum(blob):
    """Sum counts for regular groupings (excluding no-group and totals rows).

    ``blob`` is the JSON string stored in dashboard_runs.grouping_counts.
    Returns None when blob is NULL or unparseable.
    """
    if blob is None:
        return None
    try:
        counts = json.loads(blob)
    except (ValueError, TypeError):
        return None
    return sum(v for k, v in counts.items() if k not in _SPECIAL_KEYS and v is not None)


def grouping_counts_to_no_group(blob):
    """Extract the no-group row count from a grouping_counts blob.

    Returns None when blob is NULL, unparseable, or has no no-group entry.
    """
    if blob is None:
        return None
    try:
        counts = json.loads(blob)
    except (ValueError, TypeError):
        return None
    return counts.get(NoGroupGrouping.MARKER)


class DashboardRegistry:
    """Read/write dashboard metadata to ToolsDB (or local MariaDB)."""

    def __init__(self, conn=None):
        self._conn = conn
        # hostname -> (id, name), loaded lazily on first wiki resolution.
        self._wiki_cache = None

    @property
    def conn(self):
        if self._conn is None:
            self._conn = get_connection()
            ensure_schema(self._conn)
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _load_wiki_cache(self):
        """Preload the (tiny) wikis table into memory, once per run."""
        sql = "SELECT id, hostname, name FROM wikis"
        with self.conn.cursor() as cur:
            cur.execute(sql)
            return {row["hostname"]: (row["id"], row["name"]) for row in cur.fetchall()}

    def _get_or_create_wiki(self, site_hostname, site_name):
        """Return the wikis.id for a hostname, creating the row if new.

        Existing wiki resolves from the cache (no id burn); a changed display
        name self-heals via UPDATE.
        """
        if self._wiki_cache is None:
            self._wiki_cache = self._load_wiki_cache()

        if site_hostname in self._wiki_cache:
            wiki_id, cached_name = self._wiki_cache[site_hostname]
            if cached_name != site_name:
                with self.conn.cursor() as cur:
                    cur.execute(
                        "UPDATE wikis SET name = %s WHERE id = %s",
                        (site_name, wiki_id),
                    )
                self._wiki_cache[site_hostname] = (wiki_id, site_name)
            return wiki_id

        # New wiki: one INSERT.
        with self.conn.cursor() as cur:
            cur.execute(
                "INSERT INTO wikis (hostname, name) VALUES (%s, %s)",
                (site_hostname, site_name),
            )
            wiki_id = cur.lastrowid
        self._wiki_cache[site_hostname] = (wiki_id, site_name)
        return wiki_id

    def _get_or_create_page(
        self,
        wiki_id,
        page_id,
        page_url,
        page_title,
        namespace_canonical,
        namespace_localized,
        root_page,
    ):
        """Return the pages.id for a (wiki, page_id), creating/refreshing it.

        Read-then-targeted-UPDATE (not INSERT ... ON DUPLICATE KEY) so
        re-recording burns no AUTO_INCREMENT id. Creation columns
        (page_creator/page_created_at) are left to the backfiller.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM pages WHERE wiki_id = %s AND page_id = %s",
                (wiki_id, page_id),
            )
            row = cur.fetchone()
            if row is not None:
                pages_id = row["id"]
                cur.execute(
                    """\
                    UPDATE pages
                    SET page_url = %s, page_title = %s,
                        namespace_canonical = %s, namespace_localized = %s,
                        root_page = %s
                    WHERE id = %s
                    """,
                    (
                        page_url,
                        page_title,
                        namespace_canonical,
                        namespace_localized,
                        root_page,
                        pages_id,
                    ),
                )
                return pages_id

            cur.execute(
                """\
                INSERT INTO pages
                    (wiki_id, page_id, page_url, page_title,
                     namespace_canonical, namespace_localized, root_page)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    wiki_id,
                    page_id,
                    page_url,
                    page_title,
                    namespace_canonical,
                    namespace_localized,
                    root_page,
                ),
            )
            return cur.lastrowid

    def record(
        self,
        site_hostname,
        page_id,
        page_url,
        page_title,
        site_name,
        namespace_canonical,
        namespace_localized,
        root_page,
    ):
        """Record a dashboard, keyed on its stable (wiki, page_id).

        Resolves the wiki and shared pages row, then ensures a dashboards row.
        page_id is stable across renames, so identity (and run history) survives
        a move.
        """
        wiki_id = self._get_or_create_wiki(site_hostname, site_name)
        page_pk = self._get_or_create_page(
            wiki_id,
            page_id,
            page_url,
            page_title,
            namespace_canonical,
            namespace_localized,
            root_page,
        )
        self._get_or_create_dashboard(page_pk)
        self.conn.commit()

    def _get_or_create_dashboard(self, page_pk):
        """Return the dashboards.id for a page, creating the row if new.

        Read-then-write on the unique page_pk, so an existing dashboard burns no
        AUTO_INCREMENT id on re-record.
        """
        with self.conn.cursor() as cur:
            cur.execute("SELECT id FROM dashboards WHERE page_pk = %s", (page_pk,))
            row = cur.fetchone()
            if row is not None:
                return row["id"]
            cur.execute("INSERT INTO dashboards (page_pk) VALUES (%s)", (page_pk,))
            return cur.lastrowid

    @staticmethod
    def _utc_now_str():
        """Naive-UTC DATETIME string, matching the schema's DATETIME columns."""
        return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%d %H:%M:%S")

    def record_configuration(
        self,
        page_metadata,
        facets,
        introduced_by_rev_id=None,
        introduced_at=None,
        author=None,
    ):
        """Get-or-create one configuration row for a dashboard, keyed on hash.

        Change-gated via uq_dashboard_config: a recurring hash reuses the row
        (no id burn, no column rows); a new hash inserts the facet row + its
        ordered column rows and stamps provenance (write-once). Commits.
        """
        wiki_id = self._get_or_create_wiki(
            page_metadata["site_hostname"], page_metadata["site_name"]
        )
        page_pk = self._get_or_create_page(
            wiki_id,
            page_metadata["page_id"],
            page_metadata["page_url"],
            page_metadata["page_title"],
            page_metadata["namespace_canonical"],
            page_metadata["namespace_localized"],
            page_metadata["root_page"],
        )
        dashboard_id = self._get_or_create_dashboard(page_pk)
        config_id = self._get_or_create_configuration(
            dashboard_id, facets, introduced_by_rev_id, introduced_at, author
        )
        self.conn.commit()
        return config_id

    def record_backfilled_configuration(
        self,
        dashboard_id,
        facets,
        introduced_by_rev_id=None,
        introduced_at=None,
        author=None,
    ):
        """Get-or-create a config row, then correct its provenance.

        For the forward-walk backfiller (dashboard_id comes from
        list_dashboards_for_backfill, so no wiki/page re-resolution). Idempotent
        via uq_dashboard_config and does NOT commit -- the backfiller commits
        per dashboard. Returns the config id.

        The backfiller walks full history, so it holds the authoritative
        introducing revision; the live writer only has the page head (a later,
        approximate guess). When the row already exists, overwrite provenance
        with the backfiller's values iff they are strictly earlier (or the row
        has none) -- so backfilling corrects a live-written row without
        clobbering already-earlier data, and is safe to re-run.
        """
        config_id = self._get_or_create_configuration(
            dashboard_id, facets, introduced_by_rev_id, introduced_at, author
        )
        if introduced_at is not None:
            self._correct_configuration_provenance(
                config_id, introduced_by_rev_id, introduced_at, author
            )
        return config_id

    def _correct_configuration_provenance(
        self, config_id, introduced_by_rev_id, introduced_at, author
    ):
        """Overwrite a config's provenance iff ``introduced_at`` is earlier than
        the stored value (or the stored value is NULL). Does NOT commit."""
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                UPDATE dashboard_configurations
                SET introduced_by_rev_id = %s, introduced_at = %s, author = %s
                WHERE id = %s
                  AND (introduced_at IS NULL OR introduced_at > %s)
                """,
                (
                    introduced_by_rev_id,
                    introduced_at,
                    author,
                    config_id,
                    introduced_at,
                ),
            )

    def link_run_to_configuration(self, revision_id, configuration_id):
        """Set dashboard_runs.configuration_id for a run matched by revision_id.

        Only unlinked rows (configuration_id IS NULL), so the two writers --
        backfiller and live path -- never clobber each other. Does NOT commit.
        Returns whether a row was updated.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                UPDATE dashboard_runs
                SET configuration_id = %s
                WHERE revision_id = %s AND configuration_id IS NULL
                """,
                (configuration_id, revision_id),
            )
            return cur.rowcount > 0

    def _get_or_create_configuration(
        self, dashboard_id, facets, introduced_by_rev_id, introduced_at, author
    ):
        """Return the config id for (dashboard_id, hash), inserting if new.

        Read-then-write on uq_dashboard_config so a recurring hash burns no id.
        On insert, writes the facet row plus its ordered column rows.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                SELECT id FROM dashboard_configurations
                WHERE dashboard_id = %s AND config_hash = %s
                """,
                (dashboard_id, facets.config_hash),
            )
            row = cur.fetchone()
            if row is not None:
                return row["id"]
            cur.execute(
                """\
                INSERT INTO dashboard_configurations
                    (dashboard_id, config_hash, introduced_by_rev_id,
                     introduced_at, author, selector_sparql, selector_mentions,
                     grouping_predicate, grouping_property, grouping_type,
                     grouping_threshold, higher_grouping, explicit_groupings,
                     row_totals, row_no_group, grouping_link_mode)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s)
                """,
                (
                    dashboard_id,
                    facets.config_hash,
                    introduced_by_rev_id,
                    introduced_at,
                    author,
                    facets.selector_sparql,
                    facets.selector_mentions,
                    facets.grouping_predicate,
                    facets.grouping_property,
                    facets.grouping_type,
                    facets.grouping_threshold,
                    facets.higher_grouping,
                    facets.explicit_groupings,
                    facets.row_totals,
                    facets.row_no_group,
                    facets.grouping_link_mode,
                ),
            )
            config_id = cur.lastrowid
            self._insert_configuration_columns(cur, config_id, facets.columns)
            return config_id

    @staticmethod
    def _insert_configuration_columns(cur, config_id, columns):
        """Insert the ordered column rows for a freshly created config row."""
        if not columns:
            return
        cur.executemany(
            """\
            INSERT INTO dashboard_configuration_columns
                (configuration_id, position, column_type, property_id,
                 qualifier_id, value, value_item, value_traversal,
                 reference_check_kind, reference_check_tokens, source_property,
                 source_item, language, project, raw_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [
                (
                    config_id,
                    column.position,
                    column.column_type,
                    column.property_id,
                    column.qualifier_id,
                    column.value,
                    column.value_item,
                    column.value_traversal,
                    column.reference_check_kind,
                    column.reference_check_tokens,
                    column.source_property,
                    column.source_item,
                    column.language,
                    column.project,
                    column.raw_key,
                )
                for column in columns
            ],
        )

    def record_run(self, page_metadata, run: "RunResult", report_groupings=None):
        """Append one completed run for a dashboard.

        Resolves wiki/page/dashboard from ``page_metadata`` (get-or-create, so
        an unregistered page still records), then INSERTs the ``run`` and its
        per-cell counts when ``report_groupings`` is provided. Commits once.
        finished_at is stamped here in naive UTC. Append-only.
        """
        wiki_id = self._get_or_create_wiki(
            page_metadata["site_hostname"], page_metadata["site_name"]
        )
        page_pk = self._get_or_create_page(
            wiki_id,
            page_metadata["page_id"],
            page_metadata["page_url"],
            page_metadata["page_title"],
            page_metadata["namespace_canonical"],
            page_metadata["namespace_localized"],
            page_metadata["root_page"],
        )
        dashboard_id = self._get_or_create_dashboard(page_pk)
        run_id = self._insert_run(dashboard_id, wiki_id, self._utc_now_str(), run)
        if report_groupings is not None and run_id is not None:
            self._insert_run_cells(run_id, report_groupings)
        self.conn.commit()

    def _insert_run(self, dashboard_id, wiki_id, finished_at, run, ignore=False):
        """Append one dashboard_runs row.

        Returns the new run's id, or None when INSERT IGNORE skipped a
        duplicate revision_id.
        """
        verb = "INSERT IGNORE" if ignore else "INSERT"
        sql = f"""\
            {verb} INTO dashboard_runs
                (dashboard_id, wiki_id, finished_at, duration_ms, status,
                 trigger_source, triggered_by, sparql_engine, error_category, error_detail,
                 revision_id, entity_total, grouping_count, column_count,
                 grouping_counts, configuration_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        with self.conn.cursor() as cur:
            cur.execute(
                sql,
                (
                    dashboard_id,
                    wiki_id,
                    finished_at,
                    run.duration_ms,
                    run.status,
                    run.trigger_source,
                    run.triggered_by,
                    run.sparql_engine,
                    run.error_category,
                    run.error_detail,
                    run.revision_id,
                    run.entity_total,
                    run.grouping_count,
                    run.column_count,
                    run.grouping_counts,
                    run.configuration_id,
                ),
            )
            return cur.lastrowid if cur.rowcount > 0 else None

    def _insert_run_cells(self, run_id, groupings):
        """Bulk-insert dashboard_run_cells rows for one run. Does NOT commit.

        Accepts any iterable of grouping objects that expose .get_key(),
        .count, and .cells. Skips the entire insert if duplicate
        (grouping_key, column_key) pairs are detected — this indicates a
        multi-dashboard page whose tables were merged by the parser,
        producing untrustworthy mixed data.
        """
        rows = []
        for grouping in groupings:
            grouping_key = grouping.get_key()
            total = grouping.count
            for column_key, count in grouping.cells.items():
                if (
                    count is not None
                    and column_key is not None
                    and grouping_key is not None
                ):
                    rows.append((run_id, grouping_key, column_key, count, total))
        if not rows:
            return
        keys = [(r[1], r[2]) for r in rows]
        if len(keys) != len(set(keys)):
            logger.warning(
                "Skipping cells for run %s: duplicate (grouping_key, column_key) "
                "detected (likely a multi-dashboard page)",
                run_id,
            )
            return
        sql = """\
            INSERT INTO dashboard_run_cells
                (run_id, grouping_key, column_key, count, total)
            VALUES (%s, %s, %s, %s, %s)
        """
        with self.conn.cursor() as cur:
            cur.executemany(sql, rows)

    def insert_run_cells_from_parsed(self, run_id, parsed_report):
        """Bulk-insert dashboard_run_cells from a ParsedReport. Does NOT commit.

        Assembles all grouping rows (regular groupings, no_group, totals)
        and delegates to _insert_run_cells. The totals row has no grouping=
        marker in the wikitext, so its ParsedGrouping.title is None; replace
        it with TotalsGrouping.MARKER so the row gets a non-NULL grouping_key.
        """
        from dataclasses import replace

        from .line import TotalsGrouping

        all_groupings = list(parsed_report.groupings)
        if parsed_report.no_group is not None:
            all_groupings.append(parsed_report.no_group)
        if parsed_report.totals is not None:
            totals = parsed_report.totals
            if totals.title is None:
                totals = replace(totals, title=TotalsGrouping.MARKER)
            all_groupings.append(totals)
        self._insert_run_cells(run_id, all_groupings)

    def get_previous_grouping_counts(
        self, site_hostname, page_title, current_config_id
    ):
        """Return the previous OK run's grouping_counts, or None if configs diverged."""
        if current_config_id is None:
            return None
        sql = """\
            SELECT r.grouping_counts
            FROM dashboard_runs AS r
            JOIN dashboards AS d ON d.id = r.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = r.wiki_id
            -- Self-join on config to compare selector/predicate columns
            -- between the current run and previous runs.
            JOIN dashboard_configurations AS cur
                ON cur.id = %s
            JOIN dashboard_configurations AS prev
                ON prev.id = r.configuration_id
            WHERE w.hostname = %s AND p.page_title = %s
              AND r.status = 'OK'
              AND r.grouping_counts IS NOT NULL
              AND r.configuration_id IS NOT NULL
              AND prev.selector_sparql = cur.selector_sparql
              AND prev.grouping_predicate = cur.grouping_predicate
            ORDER BY r.finished_at DESC, r.id DESC
            LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (current_config_id, site_hostname, page_title))
            row = cur.fetchone()
        if row is None:
            return None
        try:
            return json.loads(row["grouping_counts"])
        except (ValueError, TypeError):
            return None

    def list_runs_missing_cells(self, dashboard_id):
        """Return (run_id, revision_id) pairs for OK runs that have a revision
        but no cells yet."""
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                SELECT r.id AS run_id, r.revision_id
                FROM dashboard_runs AS r
                WHERE r.dashboard_id = %s
                  AND r.status = 'OK'
                  AND r.revision_id IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM dashboard_run_cells c WHERE c.run_id = r.id
                  )
                """,
                (dashboard_id,),
            )
            return [(row["run_id"], row["revision_id"]) for row in cur.fetchall()]

    def update_grouping_counts(self, revision_id, grouping_counts):
        """Set grouping_counts on an existing run, only when it is still NULL.

        Idempotent: the WHERE grouping_counts IS NULL guard means a re-run never
        clobbers data that was written by a later pass. Does NOT commit.
        Returns whether a row was updated.
        """
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                UPDATE dashboard_runs
                SET grouping_counts = %s
                WHERE revision_id = %s AND grouping_counts IS NULL
                """,
                (grouping_counts, revision_id),
            )
            return cur.rowcount > 0

    def list_revisions_missing_grouping_counts(self, dashboard_id):
        """Return revision_ids for runs that have a revision but no grouping_counts."""
        with self.conn.cursor() as cur:
            cur.execute(
                """\
                SELECT revision_id FROM dashboard_runs
                WHERE dashboard_id = %s
                  AND revision_id IS NOT NULL
                  AND grouping_counts IS NULL
                """,
                (dashboard_id,),
            )
            return {row["revision_id"] for row in cur.fetchall()}

    def list_dashboards_for_backfill(
        self,
        site_hostname,
        only_missing=False,
        only_needs_update=False,
        only_needs_cells=False,
        only_needs_counts_or_cells=False,
    ):
        """Return this wiki's dashboards as (page_title, dashboard_id, wiki_id).

        The runs backfiller's join set: page_title to query the action API, and
        the resolved ids so it records via record_resolved_backfilled_run
        without re-resolving per revision. With ``only_missing``, restricts to
        dashboards that have no dashboard_runs row yet. With
        ``only_needs_update``, restricts to dashboards that have at least one
        run with a revision_id but no grouping_counts (i.e. work left for
        --update-existing). With ``only_needs_cells``, restricts to dashboards
        that have at least one OK run with a revision_id but no cell rows yet
        (i.e. work left for --update-cells). With
        ``only_needs_counts_or_cells``, restricts to dashboards that need
        either (i.e. work left for --update-existing-and-cells).
        """
        sql = """\
            SELECT p.page_title AS page_title, d.id AS dashboard_id,
                   w.id AS wiki_id
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            WHERE w.hostname = %s
        """
        if only_missing:
            sql += """\
                AND NOT EXISTS (
                    SELECT 1 FROM dashboard_runs AS r WHERE r.dashboard_id = d.id
                )
            """
        if only_needs_update:
            sql += """\
                AND EXISTS (
                    SELECT 1 FROM dashboard_runs AS r
                    WHERE r.dashboard_id = d.id
                      AND r.revision_id IS NOT NULL
                      AND r.grouping_counts IS NULL
                )
            """
        if only_needs_cells:
            sql += """\
                AND EXISTS (
                    SELECT 1 FROM dashboard_runs AS r
                    WHERE r.dashboard_id = d.id
                      AND r.status = 'OK'
                      AND r.revision_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM dashboard_run_cells c WHERE c.run_id = r.id
                      )
                )
            """
        if only_needs_counts_or_cells:
            sql += """\
                AND (
                    EXISTS (
                        SELECT 1 FROM dashboard_runs AS r
                        WHERE r.dashboard_id = d.id
                          AND r.revision_id IS NOT NULL
                          AND r.grouping_counts IS NULL
                    )
                    OR EXISTS (
                        SELECT 1 FROM dashboard_runs AS r
                        WHERE r.dashboard_id = d.id
                          AND r.status = 'OK'
                          AND r.revision_id IS NOT NULL
                          AND NOT EXISTS (
                              SELECT 1 FROM dashboard_run_cells c
                              WHERE c.run_id = r.id
                          )
                    )
                )
            """
        with self.conn.cursor() as cur:
            cur.execute(sql, (site_hostname,))
            return [
                (row["page_title"], row["dashboard_id"], row["wiki_id"])
                for row in cur.fetchall()
            ]

    def record_resolved_backfilled_run(
        self, dashboard_id, wiki_id, run: "RunResult", finished_at
    ):
        """Insert one historical run against already-resolved ids.

        For the runs backfiller (ids come from list_dashboards_for_backfill, so
        no get-or-create). Idempotent (INSERT IGNORE on uq_revision), requires
        ``run.revision_id``, and does NOT commit — the backfiller commits per
        dashboard. Returns whether a row was inserted.
        """
        if run.revision_id is None:
            raise ValueError("record_resolved_backfilled_run requires run.revision_id")
        return self._insert_run(dashboard_id, wiki_id, finished_at, run, ignore=True)

    def list_runs(self, site_hostname=None, limit=100):
        """Return recent runs across all dashboards, newest first (bounded by
        ``limit``). Joins page identity; carries status + run fields.
        """
        sql = """\
            SELECT
                p.page_url AS page_url,
                p.page_title AS page_title,
                w.hostname AS site_hostname,
                w.name AS site_name,
                r.finished_at AS finished_at,
                r.status AS status,
                r.trigger_source AS trigger_source,
                r.duration_ms AS duration_ms,
                r.sparql_engine AS sparql_engine,
                r.error_category AS error_category,
                r.error_detail AS error_detail,
                r.entity_total AS entity_total,
                r.grouping_count AS grouping_count,
                r.column_count AS column_count
            FROM dashboard_runs AS r
            JOIN dashboards AS d ON d.id = r.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = r.wiki_id
        """
        params = []
        if site_hostname:
            sql += "WHERE w.hostname = %s\n"
            params.append(site_hostname)
        sql += "ORDER BY r.finished_at DESC\n"
        sql += "LIMIT %s\n"
        params.append(limit)
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def summary(self):
        """Return headline totals for the landing page.

        - dashboards: registered dashboards.
        - entities_covered / coverage_checks: summed over each dashboard's
          latest *successful* run (entity_total, and grouping_count *
          column_count), so a dashboard reflects its last known-good size and a
          failed newest run doesn't zero it out; never-succeeded dashboards
          contribute nothing.
        - updates_last_24h: runs finished in the trailing 24 hours.
        """
        sql = f"""\
            SELECT
                (SELECT COUNT(*) FROM dashboards) AS dashboards,
                COALESCE(SUM(latest.entity_total), 0) AS entities_covered,
                COALESCE(SUM(latest.grouping_count * latest.column_count), 0)
                    AS coverage_checks,
                (SELECT COUNT(*) FROM dashboard_runs
                 WHERE finished_at >= %s) AS updates_last_24h
            FROM (
                {_LATEST_SUCCESSFUL_RUN}
            ) AS latest
            WHERE latest.rn = 1
        """
        cutoff = (
            datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=24)
        ).strftime("%Y-%m-%d %H:%M:%S")
        with self.conn.cursor() as cur:
            cur.execute(sql, (cutoff,))
            return cur.fetchone()

    def list_recently_updated(self, limit=5):
        """Return the most recently *successfully* updated dashboards, newest
        first.

        Ordered by each dashboard's latest successful run time, so the landing
        page never surfaces a dashboard whose newest run failed as "fresh".
        Carries page identity (site_hostname + page_title, the /dashboard route
        key) and that run's finished_at for a relative timestamp. Only
        dashboards with a successful run appear.
        """
        sql = f"""\
            SELECT
                w.hostname AS site_hostname,
                p.page_title AS page_title,
                latest.finished_at AS latest_finished_at
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            JOIN (
                {_LATEST_SUCCESSFUL_RUN}
            ) AS latest ON latest.dashboard_id = d.id AND latest.rn = 1
            ORDER BY latest.finished_at DESC
            LIMIT %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (limit,))
            return cur.fetchall()

    def get_dashboard(self, site_hostname, page_title):
        """Identity row for one dashboard keyed on (hostname, page_title), or
        None. Read-only: does not touch the wiki cache.
        """
        sql = """\
            SELECT
                p.page_url AS page_url,
                p.page_title AS page_title,
                p.namespace_canonical AS namespace_canonical,
                p.namespace_localized AS namespace_localized,
                p.root_page AS root_page,
                w.hostname AS site_hostname,
                w.name AS site_name
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (site_hostname, page_title))
            return cur.fetchone()

    def list_dashboard_run_history(self, site_hostname, page_title, limit=None):
        """One dashboard's runs oldest->newest; optional limit keeps newest N.
        Read-only."""
        base = """\
            SELECT
                r.finished_at AS finished_at,
                r.status AS status,
                r.trigger_source AS trigger_source,
                r.duration_ms AS duration_ms,
                r.sparql_engine AS sparql_engine,
                r.error_category AS error_category,
                r.error_detail AS error_detail,
                r.revision_id AS revision_id,
                r.entity_total AS entity_total,
                r.grouping_count AS grouping_count,
                r.column_count AS column_count,
                r.grouping_counts AS grouping_counts
            FROM dashboard_runs AS r
            JOIN dashboards AS d ON d.id = r.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = r.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
        """
        params = [site_hostname, page_title]
        if limit is None:
            sql = base + "ORDER BY r.finished_at ASC, r.id ASC\n"
        else:
            # Keep the newest N, then re-sort ascending for display.
            sql = (
                "SELECT finished_at, status, trigger_source, duration_ms,\n"
                "       sparql_engine, error_category, error_detail, revision_id,\n"
                "       entity_total, grouping_count, column_count, grouping_counts\n"
                "FROM (\n"
                + base
                + "ORDER BY r.finished_at DESC, r.id DESC\n"
                + "LIMIT %s\n"
                + ") AS recent\n"
                + "ORDER BY finished_at ASC\n"
            )
            params.append(limit)
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def list_dashboard_configurations(self, site_hostname, page_title):
        """One dashboard's config-change timeline, oldest->newest.

        Each row is an authored config change (append-only history), carrying
        introduced_at/author/introduced_by_rev_id for annotating the trend
        charts. Read-only.
        """
        sql = """\
            SELECT
                cfg.id AS id,
                cfg.config_hash AS config_hash,
                cfg.introduced_at AS introduced_at,
                cfg.author AS author,
                cfg.introduced_by_rev_id AS introduced_by_rev_id,
                cfg.grouping_type AS grouping_type,
                cfg.grouping_property AS grouping_property
            FROM dashboard_configurations AS cfg
            JOIN dashboards AS d ON d.id = cfg.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
            ORDER BY cfg.introduced_at ASC, cfg.id ASC
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (site_hostname, page_title))
            return cur.fetchall()

    def get_latest_configuration(self, site_hostname, page_title):
        """The dashboard's current config with its columns and revision history
        counts, or None if no config is recorded."""
        config_sql = f"""\
            SELECT
                cfg.id AS id,
                cfg.config_hash AS config_hash,
                cfg.introduced_at AS introduced_at,
                cfg.author AS author,
                cfg.introduced_by_rev_id AS introduced_by_rev_id,
                cfg.grouping_predicate AS grouping_predicate,
                cfg.grouping_property AS grouping_property,
                cfg.grouping_type AS grouping_type,
                cfg.grouping_threshold AS grouping_threshold,
                cfg.higher_grouping AS higher_grouping,
                cfg.selector_sparql AS selector_sparql,
                cfg.selector_mentions AS selector_mentions,
                cfg.explicit_groupings AS explicit_groupings,
                cfg.row_totals AS row_totals,
                cfg.row_no_group AS row_no_group,
                cfg.grouping_link_mode AS grouping_link_mode
            FROM dashboard_configurations AS cfg
            JOIN dashboards AS d ON d.id = cfg.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
            ORDER BY {_latest_config_order("cfg")}
            LIMIT 1
        """
        columns_sql = """\
            SELECT
                position, column_type, property_id, qualifier_id, value,
                value_item, reference_check_kind, reference_check_tokens,
                source_property, source_item, language, project, raw_key
            FROM dashboard_configuration_columns
            WHERE configuration_id = %s
            ORDER BY position ASC
        """
        # Config-timeline stats for the panel header ("Revised N times by M
        # editors"). Counts the dashboard's whole append-only config history.
        history_sql = """\
            SELECT
                COUNT(*) AS revisions,
                COUNT(DISTINCT cfg.author) AS editors
            FROM dashboard_configurations AS cfg
            JOIN dashboards AS d ON d.id = cfg.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
        """
        with self.conn.cursor() as cur:
            cur.execute(config_sql, (site_hostname, page_title))
            config = cur.fetchone()
            if config is None:
                return None
            cur.execute(columns_sql, (config["id"],))
            columns = cur.fetchall()
            cur.execute(history_sql, (site_hostname, page_title))
            history = cur.fetchone()
        return {"config": config, "columns": columns, "history": history}

    @staticmethod
    def compute_health(runs):
        """Summarize a run-history list (oldest->newest): counts, success rate,
        streak, error categories, per-metric deltas, monthly buckets, engagement.
        """
        total = len(runs)
        ok = sum(1 for r in runs if r["status"] == "OK")
        fail = total - ok
        last_success_at = next(
            (r["finished_at"] for r in reversed(runs) if r["status"] == "OK"), None
        )
        # Trailing run of failures (from the newest run backwards).
        failure_streak = 0
        for r in reversed(runs):
            if r["status"] == "FAIL":
                failure_streak += 1
            else:
                break
        error_categories = {}
        for r in runs:
            if r["status"] == "FAIL" and r["error_category"]:
                error_categories[r["error_category"]] = (
                    error_categories.get(r["error_category"], 0) + 1
                )
        return {
            "total": total,
            "ok": ok,
            "fail": fail,
            "success_rate": (ok / total) if total else None,
            "first_run_at": runs[0]["finished_at"] if runs else None,
            "last_run_at": runs[-1]["finished_at"] if runs else None,
            "last_success_at": last_success_at,
            "failure_streak": failure_streak,
            "error_categories": error_categories,
            "metrics": {
                **{
                    key: DashboardRegistry._metric_summary(
                        runs, lambda r, k=key: r.get(k)
                    )
                    for key in ("entity_total", "grouping_count", "column_count")
                },
                "entity_sum": DashboardRegistry._metric_summary(
                    runs,
                    lambda r: grouping_counts_to_entity_sum(r.get("grouping_counts")),
                ),
                "no_group": DashboardRegistry._metric_summary(
                    runs,
                    lambda r: grouping_counts_to_no_group(r.get("grouping_counts")),
                ),
            },
            "monthly_runs": DashboardRegistry._monthly_runs(runs),
            "engagement": DashboardRegistry._engagement(runs),
        }

    @staticmethod
    def _monthly_runs(runs):
        """Monthly run counts, oldest->newest, gap-filled; OK split by trigger
        (ok_cron / ok_web / ok=sum) plus fail.
        """
        if not runs:
            return []
        counts = {}
        for r in runs:
            m = r["finished_at"].strftime("%Y-%m")
            bucket = counts.setdefault(m, {"ok_cron": 0, "ok_web": 0, "fail": 0})
            if r["status"] == "OK":
                bucket["ok_web" if r.get("trigger_source") == "WEB" else "ok_cron"] += 1
            else:
                bucket["fail"] += 1
        # Contiguous month range from first to last observed month.
        first = min(counts)
        last = max(counts)
        year, month = int(first[:4]), int(first[5:7])
        end_year, end_month = int(last[:4]), int(last[5:7])
        out = []
        while (year, month) <= (end_year, end_month):
            key = f"{year:04d}-{month:02d}"
            c = counts.get(key, {"ok_cron": 0, "ok_web": 0, "fail": 0})
            out.append(
                {
                    "month": key,
                    "ok_cron": c["ok_cron"],
                    "ok_web": c["ok_web"],
                    "ok": c["ok_cron"] + c["ok_web"],
                    "fail": c["fail"],
                }
            )
            month += 1
            if month > 12:
                month = 1
                year += 1
        return out

    @staticmethod
    def _engagement(runs):
        """Manual (WEB) vs automatic (CRON) counts, web share, and last manual run"""
        web = sum(1 for r in runs if r.get("trigger_source") == "WEB")
        cron = sum(1 for r in runs if r.get("trigger_source") == "CRON")
        total = len(runs)
        last_web_at = next(
            (
                r["finished_at"]
                for r in reversed(runs)
                if r.get("trigger_source") == "WEB"
            ),
            None,
        )
        return {
            "web": web,
            "cron": cron,
            "web_share": (web / total) if total else None,
            "last_web_at": last_web_at,
        }

    @staticmethod
    def _metric_summary(runs, fn):
        """current/first + delta-since-first/since-last + series for one metric.

        ``fn(run) -> value`` extracts the metric from each run dict.
        Non-null observations only (failed runs carry no counts).
        """
        values = [v for r in runs if (v := fn(r)) is not None]
        if not values:
            return {
                "current": None,
                "first": None,
                "delta_since_first": None,
                "delta_since_last": None,
                "series": [],
            }
        current = values[-1]
        first = values[0]
        previous = values[-2] if len(values) >= 2 else None
        return {
            "current": current,
            "first": first,
            "delta_since_first": current - first,
            "delta_since_last": (current - previous) if previous is not None else None,
            "series": values,
        }

    def list_dashboards_missing_page_metadata(self, site_hostname):
        """Return dashboard pages missing page_created_at (id = pages.id)."""
        sql = """\
            SELECT
                p.id AS id,
                p.page_title AS page_title,
                w.hostname AS site_hostname
            FROM pages AS p
            JOIN dashboards AS d ON d.page_pk = p.id
            JOIN wikis AS w ON w.id = p.wiki_id
        """
        conditions = ["p.page_created_at IS NULL", "w.hostname = %s"]
        params = [site_hostname]
        sql += "WHERE " + " AND ".join(conditions) + "\n"
        sql += "ORDER BY p.id\n"
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def update_page_metadata(self, page_pk, page_creator, page_created_at):
        """Fill in the immutable page-creation columns for one page."""
        sql = """\
            UPDATE pages
            SET page_creator = %s, page_created_at = %s
            WHERE id = %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (page_creator, page_created_at, page_pk))
        self.conn.commit()

    def list_dashboards(
        self,
        site_hostname=None,
        namespace_canonical=None,
        root_page=None,
        search=None,
        status=None,
        features=None,
    ):
        """Return all registered dashboards, optionally filtered.

        Filters (all optional, combined with AND):
          - site_hostname: exact wiki hostname
          - namespace_canonical: exact canonical namespace (pass "" to match the
            Main namespace; pass None to not filter on namespace)
          - root_page: exact root page (first title segment)
          - search: case-insensitive substring match on the page title
          - status: latest-run status ('OK'|'FAIL'); filters to dashboards whose
            most recent run has that status (never-run dashboards are excluded)

        Joins pages and wikis and aliases the columns back to the historical
        shape (page_url/page_title/namespace_*/root_page/site_hostname/
        site_name) so callers and templates keep a stable shape.

        Each row also carries its latest run (latest_status/latest_finished_at/
        latest_duration_ms), LEFT-joined (NULL when never run), picked by
        ROW_NUMBER() over (finished_at DESC, id DESC). It also carries, for the
        health strip: last_success_at (newest OK run), recent_statuses (last
        RECENT_RUNS_STRIP_SIZE run tokens, oldest->newest: FAIL, NULL for an OK
        run that produced no revision (null edit), else OK) and
        failures_since_success (runs after the last OK by (finished_at, id), so
        a same-second FAIL still counts; drives the severity tint).

        Feature filters (all optional, AND-combined with the above) match on the
        dashboard's LATEST recorded configuration and are passed as a single
        `features` dict (keys below), rather than one kwarg each, so the
        route→registry boundary and adding a facet stay a one-place change:
        grouping_type/grouping_property, tracks_property, reference_check_kind,
        references_property, project, source_item, mentions (list of P/Q ids,
        all required), column_type, label_language, description_language.
        The config is LEFT-joined, so a dashboard with no recorded config still
        appears under operational-only filters; applying ANY feature filter
        necessarily excludes config-less dashboards (they can't match a config
        predicate), which is correct.
        """
        # Unpack the feature-filter dict into locals the condition-building below
        # uses. Keeping them as one dict param (not 13 kwargs) means the signature
        # and callers don't change when a facet is added.
        features = features or {}
        grouping_type = features.get("grouping_type")
        grouping_property = features.get("grouping_property")
        tracks_property = features.get("tracks_property")
        reference_check_kind = features.get("reference_check_kind")
        references_property = features.get("references_property")
        project = features.get("project")
        source_item = features.get("source_item")
        mentions = features.get("mentions")
        column_type = features.get("column_type")
        label_language = features.get("label_language")
        description_language = features.get("description_language")
        sql = f"""\
            SELECT
                p.page_url AS page_url,
                p.page_title AS page_title,
                p.namespace_canonical AS namespace_canonical,
                p.namespace_localized AS namespace_localized,
                p.root_page AS root_page,
                w.hostname AS site_hostname,
                w.name AS site_name,
                r.status AS latest_status,
                r.finished_at AS latest_finished_at,
                r.duration_ms AS latest_duration_ms,
                ok.finished_at AS last_success_at,
                strip.statuses AS recent_statuses,
                cfg.grouping_type AS grouping_type,
                cfg.grouping_property AS grouping_property,
                cfg.author AS config_author,
                cfg.introduced_at AS config_introduced_at,
                CASE
                    WHEN ok.finished_at IS NULL THEN (
                        SELECT COUNT(*) FROM dashboard_runs f
                        WHERE f.dashboard_id = d.id
                    )
                    ELSE (
                        SELECT COUNT(*) FROM dashboard_runs f
                        WHERE f.dashboard_id = d.id
                          AND (f.finished_at, f.id) > (ok.finished_at, ok.id)
                    )
                END AS failures_since_success
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
            LEFT JOIN (
                SELECT
                    dashboard_id, status, finished_at, duration_ms,
                    ROW_NUMBER() OVER (
                        PARTITION BY dashboard_id
                        ORDER BY finished_at DESC, id DESC
                    ) AS rn
                FROM dashboard_runs
            ) AS r ON r.dashboard_id = d.id AND r.rn = 1
            LEFT JOIN (
                SELECT
                    dashboard_id, id, finished_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY dashboard_id
                        ORDER BY finished_at DESC, id DESC
                    ) AS rn
                FROM dashboard_runs
                WHERE status = 'OK'
            ) AS ok ON ok.dashboard_id = d.id AND ok.rn = 1
            LEFT JOIN (
                -- The last N runs per dashboard, concatenated oldest->newest
                -- into "OK,NULL,FAIL,..." for the template to render as ticks.
                -- A null edit is an OK run that produced no revision
                -- (revision_id IS NULL); it stays a success for health, but is
                -- tokenised as NULL so the strip can render it distinctly.
                SELECT dashboard_id,
                       GROUP_CONCAT(
                           CASE
                               WHEN status = 'FAIL' THEN 'FAIL'
                               WHEN revision_id IS NULL THEN 'NULL'
                               ELSE 'OK'
                           END
                           ORDER BY finished_at ASC, id ASC
                       ) AS statuses
                FROM (
                    SELECT dashboard_id, status, revision_id, finished_at, id,
                           ROW_NUMBER() OVER (
                               PARTITION BY dashboard_id
                               ORDER BY finished_at DESC, id DESC
                           ) AS rn
                    FROM dashboard_runs
                ) ranked
                WHERE rn <= %s
                GROUP BY dashboard_id
            ) AS strip ON strip.dashboard_id = d.id
            LEFT JOIN (
                {_LATEST_CONFIG}
            ) AS cfg ON cfg.dashboard_id = d.id AND cfg.rn = 1
        """
        conditions = []
        # The strip subquery's LIMIT placeholder comes first in SQL order, so
        # it must be the first bound param, ahead of any filter conditions.
        params = [RECENT_RUNS_STRIP_SIZE]
        if site_hostname:
            conditions.append("w.hostname = %s")
            params.append(site_hostname)
        if namespace_canonical is not None:
            conditions.append("p.namespace_canonical = %s")
            params.append(namespace_canonical)
        if root_page:
            conditions.append("p.root_page = %s")
            params.append(root_page)
        if search:
            # Escape SQL LIKE wildcards and the escape character itself so
            # literal %, _ and ! are matched as-is.
            escaped = search.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            conditions.append("p.page_title LIKE %s ESCAPE '!'")
            params.append(f"%{escaped}%")
        if status:
            # r.status is the latest run's status (LEFT JOIN); a never-run
            # dashboard has NULL here and is correctly excluded by equality.
            conditions.append("r.status = %s")
            params.append(status)

        # --- Feature filters (match the LEFT-joined latest config `cfg`) ---
        if grouping_type:
            conditions.append("cfg.grouping_type = %s")
            params.append(grouping_type)
        if grouping_property:
            conditions.append("cfg.grouping_property = %s")
            params.append(grouping_property)
        if mentions:
            # Membership in the comma-padded selector bag. `mentions` is a list
            # of P/Q ids (the route always passes one); each is ANDed (all must
            # appear), so ["P31", "Q7889"] matches the exact signature of
            # "instances of video game". Tokens are uppercased to match the
            # canonical bag (unindexable leading-% LIKE; fine at current scale).
            for token in mentions:
                token = token.strip().upper()
                if token:
                    conditions.append("cfg.selector_mentions LIKE %s")
                    params.append(f"%,{token},%")
        if references_property:
            # A reference check on this property in ANY value-form: atoms-only
            # bag, so match bare atom (",S248,") OR any valued atom (",S248=...").
            atom = "S" + references_property.removeprefix("P")
            conditions.append(
                """EXISTS (
                    SELECT 1 FROM dashboard_configuration_columns AS c
                    WHERE c.configuration_id = cfg.id
                      AND (c.reference_check_tokens LIKE %s
                           OR c.reference_check_tokens LIKE %s)
                )"""
            )
            params.append(f"%,{atom},%")
            params.append(f"%,{atom}=%")
        # Single-column EXISTS facets. NOTE: `column` is interpolated into the
        # SQL via f-string, but it only ever comes from the hardcoded literal
        # tuples below — never request data. The filter VALUES are bound as %s
        # params. Keep it that way: never thread a request value into `column`.
        for column, value in (
            ("reference_check_kind", reference_check_kind),
            ("property_id", tracks_property),
            ("source_item", source_item),
        ):
            if value:
                conditions.append(
                    f"""EXISTS (
                        SELECT 1 FROM dashboard_configuration_columns AS c
                        WHERE c.configuration_id = cfg.id AND c.{column} = %s
                    )"""
                )
                params.append(value)
        # project and column_type are INDEPENDENT facets ("has a column with
        # this sitelink project" / "...of this kind"). They are NOT co-scoped to
        # one column row: a project filter implies sitelink columns, so pairing
        # it with column_type=property would be contradictory (no column is
        # both). The label-/description-language distinction is handled below by
        # label_language/description_language.
        for column, value in (
            ("project", project),
            ("column_type", column_type),
        ):
            if value:
                conditions.append(
                    f"""EXISTS (
                        SELECT 1 FROM dashboard_configuration_columns AS c
                        WHERE c.configuration_id = cfg.id AND c.{column} = %s
                    )"""
                )
                params.append(value)
        # Label-/description-language as INDEPENDENT scoped constraints.
        for col_kind, value in (
            ("label", label_language),
            ("description", description_language),
        ):
            if value:
                conditions.append(
                    """EXISTS (
                        SELECT 1 FROM dashboard_configuration_columns AS c
                        WHERE c.configuration_id = cfg.id
                          AND c.column_type = %s AND c.language = %s
                    )"""
                )
                params.append(col_kind)
                params.append(value)

        if conditions:
            sql += "WHERE " + " AND ".join(conditions) + "\n"
        sql += "ORDER BY p.page_title\n"
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def feature_facet_values(self):
        """Distinct values present across latest configs, for the by-feature
        form's autocomplete datalists. Only suggests facets that actually exist
        in the data (grounded autocomplete, no cold guessing).

        Returns a dict of sorted value lists keyed by facet name.
        """
        latest = f"({_LATEST_CONFIG}) AS cfg"
        # (key, SQL selecting a single `v` column of distinct non-null values)
        queries = {
            "grouping_property": f"""
                SELECT DISTINCT cfg.grouping_property AS v FROM {latest}
                WHERE cfg.rn = 1 AND cfg.grouping_property IS NOT NULL
            """,
            "tracks_property": f"""
                SELECT DISTINCT c.property_id AS v FROM {latest}
                JOIN dashboard_configuration_columns AS c ON c.configuration_id = cfg.id
                WHERE cfg.rn = 1 AND c.property_id IS NOT NULL
            """,
            "language": f"""
                SELECT DISTINCT c.language AS v FROM {latest}
                JOIN dashboard_configuration_columns AS c ON c.configuration_id = cfg.id
                WHERE cfg.rn = 1 AND c.language IS NOT NULL
            """,
            "project": f"""
                SELECT DISTINCT c.project AS v FROM {latest}
                JOIN dashboard_configuration_columns AS c ON c.configuration_id = cfg.id
                WHERE cfg.rn = 1 AND c.project IS NOT NULL
            """,
            "source_item": f"""
                SELECT DISTINCT c.source_item AS v FROM {latest}
                JOIN dashboard_configuration_columns AS c ON c.configuration_id = cfg.id
                WHERE cfg.rn = 1 AND c.source_item IS NOT NULL
            """,
        }
        values = {}
        with self.conn.cursor() as cur:
            for key, sql in queries.items():
                cur.execute(sql)
                values[key] = sorted(row["v"] for row in cur.fetchall())

            # Selector mentions are a comma-padded token BAG per config, not a
            # single column, so unpack every latest bag into distinct tokens.
            cur.execute(
                f"""
                SELECT cfg.selector_mentions AS bag FROM {latest}
                WHERE cfg.rn = 1 AND cfg.selector_mentions IS NOT NULL
                """
            )
            tokens = set()
            for row in cur.fetchall():
                tokens.update(t for t in (row["bag"] or "").split(",") if t)
            values["mentions"] = sorted(tokens)
        return values

    def list_wikis(self, namespace_canonical=None):
        """Return known wikis with their dashboard counts, optionally scoped
        to a namespace."""
        sql = """\
            SELECT
                w.hostname AS site_hostname,
                w.name AS site_name,
                COUNT(d.id) AS count
            FROM wikis AS w
            JOIN pages AS p ON p.wiki_id = w.id
            JOIN dashboards AS d ON d.page_pk = p.id
        """
        params = []
        if namespace_canonical is not None:
            sql += "WHERE p.namespace_canonical = %s\n"
            params.append(namespace_canonical)
        sql += """\
            GROUP BY w.id, w.hostname, w.name
            ORDER BY count DESC
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def list_namespaces(self, site_hostname=None):
        """Return distinct canonical namespaces with their dashboard counts,
        optionally scoped to a wiki."""
        sql = """\
            SELECT
                p.namespace_canonical,
                COUNT(*) AS count
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
        """
        params = []
        if site_hostname:
            sql += "WHERE w.hostname = %s\n"
            params.append(site_hostname)
        sql += """\
            GROUP BY p.namespace_canonical
            ORDER BY count DESC
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return cur.fetchall()

    def list_roots(self, site_hostname=None, namespace_canonical=None):
        """Return distinct root pages, optionally scoped by active filters.

        When wiki or namespace filters are active, only suggests roots that
        exist within that filtered set — so the autocomplete stays relevant.
        """
        sql = """\
            SELECT DISTINCT p.root_page
            FROM dashboards AS d
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = p.wiki_id
        """
        conditions = []
        params = []
        if site_hostname:
            conditions.append("w.hostname = %s")
            params.append(site_hostname)
        if namespace_canonical is not None:
            conditions.append("p.namespace_canonical = %s")
            params.append(namespace_canonical)
        if conditions:
            sql += "WHERE " + " AND ".join(conditions) + "\n"
        sql += "ORDER BY p.root_page\n"
        with self.conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            return [row["root_page"] for row in cur.fetchall()]

    def get_run_on_or_before(self, site_hostname, page_title, date_str):
        """Return the latest successful run on or before date_str (YYYY-MM-DD), or None."""
        sql = """\
            SELECT r.id AS run_id, r.finished_at AS finished_at,
                   r.entity_total AS entity_total
            FROM dashboard_runs AS r
            JOIN dashboards AS d ON d.id = r.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = r.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
              AND r.status = 'OK'
              AND DATE(r.finished_at) <= %s
            ORDER BY r.finished_at DESC, r.id DESC
            LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (site_hostname, page_title, date_str))
            return cur.fetchone()

    def fetch_run_cells(self, run_id):
        """Return all dashboard_run_cells rows for a run as a list of dicts."""
        sql = """\
            SELECT grouping_key, column_key, count, total
            FROM dashboard_run_cells
            WHERE run_id = %s
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (run_id,))
            return cur.fetchall()

    def get_earliest_successful_run_date(self, site_hostname, page_title):
        """Return the date of the earliest successful run, or None.

        PyMySQL maps SQL DATE columns to datetime.date objects.
        """
        sql = """\
            SELECT DATE(r.finished_at) AS run_date
            FROM dashboard_runs AS r
            JOIN dashboards AS d ON d.id = r.dashboard_id
            JOIN pages AS p ON p.id = d.page_pk
            JOIN wikis AS w ON w.id = r.wiki_id
            WHERE w.hostname = %s AND p.page_title = %s
              AND r.status = 'OK'
            ORDER BY r.finished_at ASC, r.id ASC
            LIMIT 1
        """
        with self.conn.cursor() as cur:
            cur.execute(sql, (site_hostname, page_title))
            row = cur.fetchone()
        return row["run_date"] if row else None

    def list_all_label_ids(self):
        """Return the set of all P/Q ids referenced across all dashboard configs."""
        sql = """\
            SELECT grouping_property AS id
            FROM dashboard_configurations
            WHERE grouping_property IS NOT NULL
            UNION
            SELECT property_id
            FROM dashboard_configuration_columns
            WHERE property_id IS NOT NULL
            UNION
            SELECT qualifier_id
            FROM dashboard_configuration_columns
            WHERE qualifier_id IS NOT NULL
            UNION
            SELECT source_item
            FROM dashboard_configuration_columns
            WHERE source_item IS NOT NULL
        """
        with self.conn.cursor() as cur:
            cur.execute(sql)
            ids = {row["id"] for row in cur.fetchall()}
        # selector_mentions is a comma-padded bag (",P195,Q861252,"); split here.
        mentions_sql = """\
            SELECT selector_mentions
            FROM dashboard_configurations
            WHERE selector_mentions IS NOT NULL
        """
        with self.conn.cursor() as cur:
            cur.execute(mentions_sql)
            for row in cur.fetchall():
                for token in row["selector_mentions"].strip(",").split(","):
                    token = token.strip()
                    if token:
                        ids.add(token)
        return ids
