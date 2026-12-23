#!/usr/bin/python
"""Flask web application."""

import logging
import os
import secrets
import threading
import traceback
from datetime import UTC, date, datetime, timedelta
from urllib.parse import quote

import pywikibot
import toolforge
from flask import (
    Flask,
    Response,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from mwoauth2 import MWOAuth2Flask
from redis import StrictRedis

from .cache import RedisCache, redis_host
from .compare_formatter import (
    build_comparison,
    column_label,
    count_table_html,
    count_table_wikitext,
    coverage_delta_table_html,
    coverage_table_html,
    coverage_table_wikitext,
)
from .dashboard_registry import (
    CHRONIC_FAILURE_THRESHOLD,
    DashboardRegistry,
    grouping_counts_to_entity_sum,
    grouping_counts_to_no_group,
)
from .label_resolver import LabelResolver, is_entity_id, warm_label_cache
from .line import NoGroupGrouping, TotalsGrouping
from .pages_processor import (
    PagesProcessor,
    ProcessingException,
    TransientServerException,
    UnsupportedWikiException,
    resolve_wiki,
)
from .sparql_utils import (
    QLeverSparqlQueryEngine,
    SparqlEngineBuilder,
    add_prefixes_to_query,
)
from .sse import run_with_sse

app = Flask(__name__)
# mwoauth2 reads app.config['OAUTH']['CLIENT_ID'] and ['CLIENT_SECRET'] automatically.
# TOOL_OAUTH__CLIENT_ID, TOOL_OAUTH__CLIENT_SECRET, TOOL_SECRET_KEY must be set in the environment.
app.config.from_prefixed_env("TOOL")
if not app.config.get("SECRET_KEY"):
    logging.getLogger(__name__).warning(
        "SECRET_KEY not set — sessions are insecure, do not use in production"
    )
    app.config["SECRET_KEY"] = "dev-only-change-in-prod"  # noqa: S105
app.config.setdefault("OAUTH", {"CLIENT_ID": "", "CLIENT_SECRET": ""})
oauth = MWOAuth2Flask(
    host="https://meta.wikimedia.org",
    user_agent=toolforge.set_user_agent("integraality"),
    app=app,
)

# Analytics is opt-in via ANALYTICS_ENABLED (set in the Toolforge deploy), not
# inferred from other env vars — so CI, review deploys, or prod-like local runs
# don't silently ping toolcounter with junk.
ANALYTICS_ENABLED = os.environ.get("ANALYTICS_ENABLED") == "1"


def no_analytics(view):
    """Mark a route as not a page view (health probes, redirects)."""
    view.track_analytics = False
    return view


@app.context_processor
def inject_analytics():
    if not ANALYTICS_ENABLED or not request.endpoint:
        return {"analytics_page": None}
    view = app.view_functions.get(request.endpoint)
    if view is not None and not getattr(view, "track_analytics", True):
        return {"analytics_page": None}
    return {"analytics_page": request.endpoint}


@app.context_processor
def inject_auth():
    return {"wiki_username": session.get("wiki_username")}


# Form token for the Main namespace, whose canonical name is the empty string
# which would otherwise collide with the "All / no filter" empty value.
MAIN_NAMESPACE_TOKEN = "(Main)"  # noqa: S105

# The charts and the run-outcome strip intentionally consume the *full* run
# history (that's the point — long-term trend + every run at a glance). Only
# the detailed runs *table* is capped, since it is the heaviest per-run markup
# (a multi-cell row each); showing the most recent N bounds DOM growth while
# the summaries stay complete. Paginating the full table is a future concern.
RUNS_TABLE_CAP = 50
# The decorative health run-strip shows only the most recent N runs, so a
# long-lived dashboard's 1000+ ticks don't fill the screen.
RUNS_STRIP_CAP = 180

# Tier-2 (config-content) filter query params on /dashboards, with human labels
# for the active-filter chips. Order here is the display order of the chips.
FEATURE_FILTER_LABELS = {
    "grouping_type": "Grouping type",
    "grouping_property": "Grouped by",
    "tracks_property": "Tracks",
    "column_type": "Column kind",
    "source_item": "Sourced from",
    "label_language": "Label language",
    "description_language": "Description language",
    "project": "Sitelink project",
    "reference_check_kind": "Reference check",
    "references_property": "References property",
    "mentions": "Selector mentions",
}
FEATURE_FILTER_KEYS = tuple(FEATURE_FILTER_LABELS)


def _mention_tokens(values):
    """Normalise raw `mentions` query values into an order-preserving,
    de-duplicated list of uppercase P/Q tokens (drops blanks)."""
    tokens = ((value or "").strip().upper() for value in values)
    return list(dict.fromkeys(token for token in tokens if token))


def _feature_chips(feature_filters):
    """Removable active-filter chips for the set feature filters. Each chip's
    remove URL is the full current query (operational + feature) minus that one
    feature value, so removing a chip preserves the other filters. `mentions` is
    multi-value: it yields one chip per token, each removing only its own token."""
    chips = []
    for key in FEATURE_FILTER_KEYS:
        value = feature_filters.get(key)
        if not value:
            continue
        label = FEATURE_FILTER_LABELS[key]
        if key == "mentions":
            for token in value:
                others = [t for t in value if t != token]
                chips.append(
                    {
                        "key": key,
                        "label": label,
                        "value": token,
                        "remove_url": url_for(
                            "dashboards", **_args_with_tokens("mentions", others)
                        ),
                    }
                )
        else:
            remaining = {k: v for k, v in request.args.items() if v and k != key}
            chips.append(
                {
                    "key": key,
                    "label": label,
                    "value": value,
                    "remove_url": url_for("dashboards", **remaining),  # ty: ignore[invalid-argument-type]
                }
            )
    return chips


def _args_with_tokens(multi_key, tokens):
    """Current query args as a url_for kwargs dict, with `multi_key` replaced by
    `tokens` (a list → repeated params). Other args are carried verbatim."""
    base = {k: v for k, v in request.args.items() if v and k != multi_key}
    if tokens:
        base[multi_key] = tokens
    return base


def get_qlever_ui_url(site_url):
    """Return the QLever UI URL for the given wiki base URL."""
    engine = SparqlEngineBuilder.make(site_url=site_url)
    if isinstance(engine, QLeverSparqlQueryEngine):
        return engine.ui_url
    return "https://qlever.dev/wikidata/"


def _resolve_wiki_params(wiki, url, page_title):
    """Resolve wiki= to (hostname, base_url, page_url).

    base_url is https://<host>/wiki/: passed to PagesProcessor.
    page_url is https://<host>/wiki/<page_title>: passed to templates for link-backs.
    Raises UnsupportedWikiException on invalid/missing/disallowed params.
    """
    hostname, base_url = resolve_wiki(wiki=wiki, url=url)
    page_url = f"https://{hostname}/wiki/{quote(page_title or '', safe=':/')}"
    return hostname, base_url, page_url


@app.template_filter("add_prefixes")
def add_prefixes_filter(query):
    """Jinja filter to add prefixes to SPARQL queries for QLever."""
    return add_prefixes_to_query(query)


_ENGINE_SHORT_NAMES = {
    "Wikidata Query Service": "WDQS",
    "Wikidata Query Service v2": "WDQSv2",
}


@app.template_filter("engine_short_name")
def engine_short_name_filter(name):
    """Shorten a stored engine name for compact display in the runs table."""
    return _ENGINE_SHORT_NAMES.get(name, name or "")


@app.template_filter("column_label")
def column_label_filter(ck, labels=None):
    return column_label(ck, labels)


@app.template_filter("column_label_with_id")
def column_label_with_id_filter(ck, labels=None):
    return column_label(ck, labels, include_id=True)


def _iso_utc(value):
    """Naive-UTC datetime -> ISO-8601 with a Z suffix (unambiguously UTC so the
    browser doesn't read it as local time), or None. Shared by the template
    filter and the chart-data builder."""
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value is not None else None


@app.template_filter("iso_utc")
def iso_utc_filter(value):
    """Template form of _iso_utc: "" for None (never-run dashboards)."""
    return _iso_utc(value) or ""


@app.template_test("older_than")
def older_than_test(value, days):
    """`ts is older_than(30)`: a naive-UTC datetime more than `days` days old."""
    if value is None:
        return False
    now = datetime.now(UTC).replace(tzinfo=None)
    return now - value > timedelta(days=days)


@app.template_filter("abbreviate")
def abbreviate_filter(value):
    """Compact large integers for stat display: 1277 -> 1.2K, 12400000 -> 12.4M.

    Below 1000, returns the plain integer. Truncates rather than rounds, so a
    count is never shown as more than reality. Handles Decimal/None from SQL sums.
    """
    if value is None:
        return "0"
    value = int(value)
    for threshold, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if abs(value) >= threshold:
            # Truncate to one decimal (not round), then drop a trailing ".0".
            truncated = int(value / threshold * 10) / 10
            return f"{truncated:.1f}".rstrip("0").rstrip(".") + suffix
    return str(value)


@app.route("/login")
@no_analytics
def login():
    next_param = request.args.get("next", "")
    session["oauth_next"] = (
        next_param
        if next_param.startswith("/") and not next_param.startswith("//")
        else url_for("index")
    )
    return redirect(oauth.authorization_url())


@app.route("/oauth/callback")
@no_analytics
def oauth_callback():
    try:
        oauth.fetch_token()
    except Exception:
        app.logger.exception("OAuth callback failed")
        return render_template(
            "oauth_callback_error.html",
            already_logged_in=oauth.has_access_token(),
        ), 400
    session.permanent = True
    profile = oauth.profile()
    if profile is not None:
        session["wiki_username"] = profile["username"]
    else:
        app.logger.warning("OAuth login succeeded but profile() returned None")
    next_url = session.pop("oauth_next", url_for("index"))
    return redirect(next_url)


@app.route("/logout")
@no_analytics
def logout():
    try:
        oauth.pop_access_token()
    except KeyError:
        pass
    session.pop("wiki_username", None)
    session.permanent = False
    return redirect(url_for("index"))


@app.route("/healthz")
@no_analytics
def healthcheck():
    return jsonify(status="healthy")


@app.route("/")
def index():
    # The landing page degrades gracefully: if the registry is unavailable,
    # still render the hero/links rather than 500 on the site's front door.
    summary = None
    recent = []
    try:
        with DashboardRegistry() as registry:
            summary = registry.summary()
            recent = registry.list_recently_updated(limit=5)
    except Exception:
        app.logger.exception(
            "Landing-page registry read failed; rendering without stats"
        )
    return render_template("index.html", summary=summary, recent=recent)


@app.route("/browse")
@no_analytics
def browse():
    # /browse was the original (published) name; /dashboards is now canonical.
    # Redirect so existing links/bookmarks keep working, carrying any filters.
    return redirect(url_for("dashboards", **request.args), code=301)  # ty: ignore[invalid-argument-type]


@app.route("/dashboards")
def dashboards():
    site_hostname = request.args.get("wiki")
    namespace = request.args.get("namespace")
    root_page = request.args.get("root")
    search = request.args.get("search")
    status = request.args.get("status")
    # The Main namespace has an empty canonical name, which collides with the
    # "no filter" sentinel. The form uses the token "(Main)" for it; translate
    # it back to the real empty-string canonical for the query.
    namespace_filter = namespace
    if namespace == MAIN_NAMESPACE_TOKEN:
        namespace_filter = ""
    # A namespace filter is active when the param is present (even if it
    # resolves to the empty-string Main namespace); "All" omits the param.
    namespace_active = namespace_filter is not None and (
        namespace_filter != "" or namespace == MAIN_NAMESPACE_TOKEN
    )
    # Tier 2: feature facets (config-content filters). Progressive-disclosure —
    # the expander auto-opens when any of these is active (e.g. a pivot link).
    # `mentions` is multi-value (AND-combined): read every value, uppercased and
    # de-duplicated (order-preserving); the rest are single-value.
    feature_filters = {
        key: (request.args.get(key) or None)
        for key in FEATURE_FILTER_KEYS
        if key != "mentions"
    }
    feature_filters["mentions"] = _mention_tokens(request.args.getlist("mentions"))
    features_active = any(feature_filters.values())
    is_filtered = (
        any([site_hostname, namespace_active, root_page, search, status])
        or features_active
    )
    with DashboardRegistry() as registry:
        dashboards = registry.list_dashboards(
            site_hostname=site_hostname,
            namespace_canonical=namespace_filter if namespace_active else None,
            root_page=root_page,
            search=search,
            status=status,
            features=feature_filters,
        )
        wikis = registry.list_wikis(
            namespace_canonical=namespace_filter if namespace_active else None,
        )
        namespaces = registry.list_namespaces(site_hostname=site_hostname)
        roots = registry.list_roots(
            site_hostname=site_hostname,
            namespace_canonical=namespace_filter if namespace_active else None,
        )
        facet_values = registry.feature_facet_values()
    active_chips = _feature_chips(feature_filters)
    labels = _resolve_labels_for_dashboards(facet_values, feature_filters)
    return render_template(
        "dashboards.html",
        dashboards=dashboards,
        is_filtered=is_filtered,
        wikis=wikis,
        namespaces=namespaces,
        roots=roots,
        selected_wiki=site_hostname,
        selected_namespace=namespace,
        selected_root=root_page,
        search=search,
        selected_status=status,
        chronic_failure_threshold=CHRONIC_FAILURE_THRESHOLD,
        main_namespace_token=MAIN_NAMESPACE_TOKEN,
        feature_filters=feature_filters,
        features_active=features_active,
        facet_values=facet_values,
        active_chips=active_chips,
        labels=labels,
    )


@app.route("/runs")
def runs():
    site_hostname = request.args.get("wiki")
    with DashboardRegistry() as registry:
        run_list = registry.list_runs(site_hostname=site_hostname)
    return render_template(
        "runs.html",
        runs=run_list,
        selected_wiki=site_hostname,
    )


def _chart_data(history, health, config_changes=None, latest_config=None):
    """Client-side chart series as a plain dict (emitted via | tojson)."""
    # entity_sum is shown by default only when total or no_group data is absent,
    # i.e. when the dashboard has no totals row or no no-group row — it serves
    # as the best available proxy metric in those cases.
    cfg = (latest_config or {}).get("config") or {}
    entity_sum_hidden = cfg.get("row_totals", True) and cfg.get("row_no_group", True)
    return {
        "labels": [_iso_utc(r["finished_at"]) for r in history],
        "entity_total": [r["entity_total"] for r in history],
        "no_group": [
            grouping_counts_to_no_group(r.get("grouping_counts")) for r in history
        ],
        "entity_sum": [
            grouping_counts_to_entity_sum(r.get("grouping_counts")) for r in history
        ],
        "entity_sum_hidden": entity_sum_hidden,
        "grouping_count": [r["grouping_count"] for r in history],
        "column_count": [r["column_count"] for r in history],
        "duration_s": [
            (r["duration_ms"] / 1000) if r["duration_ms"] is not None else None
            for r in history
        ],
        "month_labels": [b["month"] for b in health["monthly_runs"]],
        "month_ok_cron": [b["ok_cron"] for b in health["monthly_runs"]],
        "month_ok_web": [b["ok_web"] for b in health["monthly_runs"]],
        "month_fail": [b["fail"] for b in health["monthly_runs"]],
        "config_changes": [
            {
                "at": _iso_utc(c["introduced_at"]),
                "author": c["author"],
                "rev_id": c["introduced_by_rev_id"],
            }
            # Only changes with a known timestamp can be placed on the time axis.
            for c in (config_changes or [])
            if c["introduced_at"] is not None
        ],
    }


def _resolve_labels(ids):
    """Resolve P/Q ids from Redis cache only — no pywikibot network call.

    Cache misses fall back to bare ids instantly. A background thread is fired
    to warm the cache via pywikibot so the next request gets labels.
    The cache is also warmed by the bot side (pages_processor) on each run.
    """
    if not ids:
        return {}
    ids = set(ids)
    try:
        cache_client = StrictRedis(host=redis_host(), decode_responses=False)
        cache = RedisCache(cache_client=cache_client)
        result = LabelResolver(repo=None, cache=cache).resolve(ids, cache_only=True)
    except Exception:
        app.logger.debug(
            "Label resolution failed; rendering without labels", exc_info=True
        )
        return {}

    # Fire a background thread to warm any ids that were cache misses.
    missed = {eid for eid in ids if is_entity_id(eid) and result.get(eid) == eid}
    if missed:

        def _warm():
            try:
                repo = pywikibot.Site("wikidata", "wikidata").data_repository()
                warm_label_cache(missed, repo=repo, cache=cache)
            except Exception:  # noqa: S110
                pass

        threading.Thread(target=_warm, daemon=True).start()

    return result


def _resolve_labels_for_dashboards(facet_values, feature_filters):
    """Collect P/Q ids from facet_values and active filters, resolve labels."""
    ids = set()
    for key, values in facet_values.items():
        ids.update(v for v in values if is_entity_id(v))
    for key, value in feature_filters.items():
        if key == "mentions":
            ids.update(v for v in (value or []) if is_entity_id(v))
        elif value and is_entity_id(value):
            ids.add(value)
    return _resolve_labels(ids)


def _config_label_ids(latest_config):
    """Extract P/Q ids from a latest_config dict for label resolution."""
    if not latest_config:
        return set()
    cfg = latest_config.get("config") or {}
    cols = latest_config.get("columns") or []
    ids = set()
    if cfg.get("grouping_property"):
        ids.add(cfg["grouping_property"])
    for col in cols:
        if col.get("property_id"):
            ids.add(col["property_id"])
        if col.get("qualifier_id"):
            ids.add(col["qualifier_id"])
        if col.get("source_item"):
            ids.add(col["source_item"])
    mentions = (cfg.get("selector_mentions") or "").strip(",").split(",")
    ids.update(m for m in mentions if m)
    return ids


def _resolve_config_labels(latest_config):
    return _resolve_labels(_config_label_ids(latest_config))


@app.route("/dashboard")
def dashboard():
    site_hostname = request.args.get("wiki")
    page_title = request.args.get("page")
    with DashboardRegistry() as registry:
        identity = registry.get_dashboard(site_hostname, page_title)
        if identity is None:
            return render_template("page_not_found.html", title="Dashboard"), 404
        history = registry.list_dashboard_run_history(site_hostname, page_title)
        health = registry.compute_health(history)
        config_changes = registry.list_dashboard_configurations(
            site_hostname, page_title
        )
        latest_config = registry.get_latest_configuration(site_hostname, page_title)
    labels = _resolve_config_labels(latest_config)
    return render_template(
        "dashboard_history.html",
        dashboard=identity,
        history=history,
        health=health,
        latest_config=latest_config,
        labels=labels,
        chart_data=_chart_data(history, health, config_changes, latest_config),
        has_duration=any(r["duration_ms"] is not None for r in history),
        chronic_failure_threshold=CHRONIC_FAILURE_THRESHOLD,
        runs_table_cap=RUNS_TABLE_CAP,
        runs_strip_cap=RUNS_STRIP_CAP,
    )


def _collect_compare_label_ids(cmp, latest_config):
    """Collect P/Q ids to resolve for the /compare page."""
    ids = _config_label_ids(latest_config)
    for gk in cmp["groupings"]:
        if gk and is_entity_id(gk):
            ids.add(gk)
    for ck in cmp["columns"]:
        for part in ck.split("/"):
            if is_entity_id(part):
                ids.add(part)
            elif part.startswith("S") and part[1:].isdigit():
                ids.add("P" + part[1:])
    return ids


def _apply_compare_filters(cmp, include_totals, include_no_group, selected_columns):
    """Return (cmp_filtered, active_columns) after applying row/column filters.

    Empty selected_columns means "no filter applied yet" (all columns shown),
    matching the initial form state. A non-empty list is treated as an allow-list.
    """
    filtered_groupings = [
        gk
        for gk in cmp["groupings"]
        if not (gk == TotalsGrouping.MARKER and not include_totals)
        and not (gk == NoGroupGrouping.MARKER and not include_no_group)
    ]
    cmp_filtered = {**cmp, "groupings": filtered_groupings}
    active_columns = (
        [c for c in cmp["columns"] if c in selected_columns]
        if selected_columns
        else cmp["columns"]
    )
    return cmp_filtered, active_columns


@app.route("/compare")
def compare():
    site_hostname = request.args.get("wiki")
    page_title = request.args.get("page")
    before_date = request.args.get("before", "")
    after_date = request.args.get("after", "")
    submitted = bool(before_date and after_date)
    include_totals = "include_totals" in request.args or not submitted
    include_no_group = "include_no_group" in request.args or not submitted
    selected_columns = request.args.getlist("columns")

    with DashboardRegistry() as registry:
        identity = registry.get_dashboard(site_hostname, page_title)
        if identity is None:
            return render_template("page_not_found.html", title="Dashboard"), 404

        earliest_date = registry.get_earliest_successful_run_date(
            site_hostname, page_title
        )

        ctx = {
            "dashboard": identity,
            "earliest_date": earliest_date,
            "before_date": before_date,
            "after_date": after_date,
        }

        if not submitted:
            return render_template("compare.html", error=None, result=None, **ctx)

        try:
            date.fromisoformat(before_date)
            date.fromisoformat(after_date)
        except ValueError:
            return render_template(
                "compare.html",
                error="Invalid date format.",
                result=None,
                **ctx,
            )

        if after_date <= before_date:
            return render_template(
                "compare.html",
                error="'After' date must be later than 'Before' date.",
                result=None,
                **ctx,
            )

        run_before = registry.get_run_on_or_before(
            site_hostname, page_title, before_date
        )
        run_after = registry.get_run_on_or_before(site_hostname, page_title, after_date)

        if run_before is None:
            return render_template(
                "compare.html",
                error=f"No successful run found on or before {before_date}."
                + (f" Earliest available: {earliest_date}." if earliest_date else ""),
                result=None,
                **ctx,
            )
        if run_after is None:
            return render_template(
                "compare.html",
                error=f"No successful run found on or before {after_date}."
                + (f" Earliest available: {earliest_date}." if earliest_date else ""),
                result=None,
                **ctx,
            )

        before_cells = registry.fetch_run_cells(run_before["run_id"])
        after_cells = registry.fetch_run_cells(run_after["run_id"])
        latest_config = registry.get_latest_configuration(site_hostname, page_title)

    cmp = build_comparison(before_cells, after_cells)
    actual_before = run_before["finished_at"].strftime("%Y-%m-%d")
    actual_after = run_after["finished_at"].strftime("%Y-%m-%d")

    cmp_filtered, active_columns = _apply_compare_filters(
        cmp, include_totals, include_no_group, selected_columns
    )

    cfg = (latest_config or {}).get("config") or {}
    grouping_property = cfg.get("grouping_property")
    labels = _resolve_labels(_collect_compare_label_ids(cmp, latest_config))
    grouping_label = labels.get(grouping_property) if grouping_property else None

    view_mode = request.args.get("view", "side-by-side")

    result = {
        "actual_before": actual_before,
        "actual_after": actual_after,
        "count_html": count_table_html(
            cmp_filtered,
            actual_before,
            actual_after,
            labels=labels,
            grouping_label=grouping_label,
        ),
        "coverage_html": coverage_table_html(
            cmp_filtered,
            actual_before,
            actual_after,
            columns=active_columns,
            labels=labels,
            grouping_label=grouping_label,
        ),
        "coverage_delta_html": coverage_delta_table_html(
            cmp_filtered,
            actual_before,
            actual_after,
            columns=active_columns,
            labels=labels,
            grouping_label=grouping_label,
        ),
        "count_wikitext": count_table_wikitext(
            cmp_filtered,
            actual_before,
            actual_after,
            grouping_label=grouping_label,
        ),
        "coverage_wikitext": coverage_table_wikitext(
            cmp_filtered,
            actual_before,
            actual_after,
            columns=active_columns,
            grouping_label=grouping_label,
        ),
        "all_columns": cmp["columns"],
        "active_columns": active_columns,
        "no_cells_before": len(before_cells) == 0,
        "no_cells_after": len(after_cells) == 0,
        "include_totals": include_totals,
        "include_no_group": include_no_group,
        "labels": labels,
        "view_mode": view_mode,
    }

    return render_template("compare.html", error=None, result=result, **ctx)


@app.route("/update")
def update():
    if not oauth.has_access_token():
        return render_template(
            "oauth_login.html",
            next=request.full_path.rstrip("?"),
            page_title=request.args.get("page"),
        ), 401
    wiki = request.args.get("wiki")
    url = request.args.get("url")
    page_title = request.args.get("page")
    try:
        hostname, base_url, page_url = _resolve_wiki_params(wiki, url, page_title)
    except UnsupportedWikiException as e:
        return (
            render_template(
                "update_error.html",
                page_title=page_title,
                page_url=None,
                error_message=e,
            ),
            422,
        )
    # shortcut: single-slot nonce, only one /update tab can trigger a stream at a time.
    nonce = secrets.token_urlsafe(16)
    session["update_nonce"] = nonce
    return render_template(
        "update_stream.html",
        page_title=page_title,
        page_url=page_url,
        wiki_hostname=hostname,
        qlever_ui_url=get_qlever_ui_url(base_url),
        sparql_prefixes=add_prefixes_to_query(""),
        nonce=nonce,
    )


@app.route("/update/stream")
def update_stream():
    if not oauth.has_access_token():
        return jsonify(error="Unauthorized"), 401
    nonce = request.args.get("token")
    if not nonce or nonce != session.pop("update_nonce", None):
        return jsonify(error="Invalid or expired token"), 403
    wiki = request.args.get("wiki")
    url = request.args.get("url")
    page_title = request.args.get("page")
    try:
        _hostname, base_url, _page_url = _resolve_wiki_params(wiki, url, page_title)
    except UnsupportedWikiException as e:
        return (
            render_template(
                "update_error.html",
                page_title=page_title,
                page_url=None,
                error_message=e,
            ),
            422,
        )

    wiki_username = session.get("wiki_username")

    def do_update():
        processor = PagesProcessor(base_url)
        return processor.process_one_page(page_title, triggered_by=wiki_username)

    return Response(
        run_with_sse(do_update),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/queries")
def queries():
    wiki = request.args.get("wiki")
    url = request.args.get("url")
    page_title = request.args.get("page")
    column_key = request.args.get("column") or request.args.get("property")
    output_format = request.args.get("format")
    processor = None
    page_url = None
    try:
        _hostname, base_url, page_url = _resolve_wiki_params(wiki, url, page_title)
        processor = PagesProcessor(base_url)
        stats = processor.make_stats_object_for_page_title(page_title)
        grouping = request.args.get("grouping")
        query_data = stats.get_queries_for_column(column_key, grouping)

        column = query_data["column"]
        positive_query = query_data["positive_query"]
        negative_query = query_data["negative_query"]
        formatted_predicate = query_data["formatted_predicate"]
        qlever_ui_url = get_qlever_ui_url(base_url)

        if output_format == "json":
            return jsonify(
                page_title=page_title,
                page_url=page_url,
                column=column.get_key(),
                grouping=grouping,
                formatted_predicate=formatted_predicate,
                positive_query=positive_query,
                negative_query=negative_query,
                qlever_ui_url=qlever_ui_url,
            )

        return render_template(
            "queries.html",
            page_title=page_title,
            page_url=page_url,
            column=column,
            grouping=grouping,
            formatted_predicate=formatted_predicate,
            positive_query=positive_query,
            negative_query=negative_query,
            qlever_ui_url=qlever_ui_url,
        )
    except TransientServerException as e:
        if output_format == "json":
            return jsonify(error=str(e)), 503
        return (
            render_template(
                "queries_transient_error.html",
                page_title=page_title,
                page_url=page_url,
                error_message=e,
            ),
            503,
        )
    except ProcessingException as e:
        if output_format == "json":
            return jsonify(error=str(e)), 422
        return (
            render_template(
                "queries_error.html",
                page_title=page_title,
                page_url=page_url,
                error_message=e,
            ),
            422,
        )
    except Exception as e:
        if output_format == "json":
            return jsonify(error=str(e)), 500
        return (
            render_template(
                "queries_unknown_error.html",
                page_title=page_title,
                page_url=page_url,
                error_message=traceback.format_exception(type(e), e, e.__traceback__),
            ),
            500,
        )


@app.errorhandler(404)
def page_not_found(error):
    return render_template("page_not_found.html", title="Page not found"), 404


if __name__ == "__main__":
    app.run()
