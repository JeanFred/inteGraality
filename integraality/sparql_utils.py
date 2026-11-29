"""SPARQL engine abstraction (WDQS and QLever)."""

import time

import pywikibot
import pywikibot.data.sparql
import requests
from rdflib.plugins.sparql.processor import prepareQuery

from .error_category import ErrorCategory


class QueryException(Exception):
    # Neutral default: a query failed for a reason we haven't classified.
    # Subclasses below assert a specific, honest cause.
    error_category = ErrorCategory.ERROR

    def __init__(self, message, query):
        super().__init__(message)
        self.query = query


class QuerySyntaxException(QueryException):
    """A SPARQL query failed local syntax validation before being sent.

    The user's query is malformed -- they must fix it."""

    error_category = ErrorCategory.QUERY


class QueryTimeoutException(QueryException):
    """An endpoint took too long. Could be a transient slow moment, a
    genuinely too-expensive query, or a subtly broken one (e.g. an accidental
    cartesian product) -- indistinguishable from the timeout alone, so its own
    category rather than forced into query/transient."""

    error_category = ErrorCategory.TIMEOUT


class BackendUnavailableException(QueryException):
    """The SPARQL endpoint was unreachable/erroring (not the user's query).
    Retry later."""

    error_category = ErrorCategory.TRANSIENT


UNKNOWN_VALUE_PREFIX = "http://www.wikidata.org/.well-known/genid/"


class UnsupportedSparqlEngineException(Exception):
    pass


class SparqlEngineBuilder:
    @staticmethod
    def make(sparql_endpoint=None, site_url=None):
        """Create appropriate SPARQL engine based on endpoint and site URL.

        If site_url points to Wikimedia Commons, force the QLever
        wikimedia-commons endpoint regardless of sparql_endpoint.
        """
        if site_url and "commons.wikimedia.org" in site_url:
            return QLeverSparqlQueryEngine(
                endpoint="https://qlever.dev/api/wikimedia-commons"
            )
        if sparql_endpoint:
            if (
                sparql_endpoint.lower() == "wdqsv2"
                or "query-next.wikidata.org" in sparql_endpoint
            ):
                return WdqsV2SparqlQueryEngine()
            elif "qlever" in sparql_endpoint.lower():
                return QLeverSparqlQueryEngine()
            elif "query.wikidata.org" in sparql_endpoint.lower():
                return WdqsSparqlQueryEngine()
            else:
                raise UnsupportedSparqlEngineException(
                    f"The {sparql_endpoint} URL provided is not supported"
                )
        return WdqsSparqlQueryEngine()


class SparqlQueryEngine:
    def select(self, query):
        """Run a SPARQL SELECT query.

        Template method: subclasses implement _do_select. Kept as a
        single entry point so cross-cutting concerns (e.g. validation)
        live in one place rather than in every engine.
        """
        validate_query_syntax(query)
        return self._do_select(query)

    def _do_select(self, query):
        raise NotImplementedError


class WdqsSparqlQueryEngine(SparqlQueryEngine):
    name = "Wikidata Query Service"

    def __init__(self):
        self.sq = pywikibot.data.sparql.SparqlQuery(
            endpoint="https://query.wikidata.org/sparql",
            entity_url="http://www.wikidata.org/entity/",
        )

    def _do_select(self, query):
        try:
            result = self.sq.select(query)
        except (pywikibot.exceptions.ApiTimeoutError, pywikibot.exceptions.ServerError):
            raise QueryTimeoutException(
                "The Wikidata Query Service timed out when running a SPARQL query. "
                "You might be trying to do something too expensive.",
                query=query,
            )

        if result is None:
            # None (not []) means a malformed/error body from WDQS; treat as transient.
            raise BackendUnavailableException(
                "The Wikidata Query Service returned no result "
                "(it may be overloaded or timing out); please try again later.",
                query=query,
            )

        return result


STANDARD_PREFIXES = [
    "PREFIX wd: <http://www.wikidata.org/entity/>",
    "PREFIX wdt: <http://www.wikidata.org/prop/direct/>",
    "PREFIX p: <http://www.wikidata.org/prop/>",
    "PREFIX ps: <http://www.wikidata.org/prop/statement/>",
    "PREFIX pq: <http://www.wikidata.org/prop/qualifier/>",
    "PREFIX pr: <http://www.wikidata.org/prop/reference/>",
    "PREFIX prov: <http://www.w3.org/ns/prov#>",
    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>",
    "PREFIX schema: <http://schema.org/>",
    "PREFIX bd: <http://www.bigdata.com/rdf#>",
    "PREFIX wikibase: <http://wikiba.se/ontology#>",
    "PREFIX wdno: <http://www.wikidata.org/prop/novalue/>",
]


def add_prefixes_to_query(query):
    """Prepend standard Wikidata prefixes so QLever can resolve them.

    Also reused by validate_query_syntax so the local parser resolves
    the same prefixes WDQS provides implicitly.
    """
    return "\n".join(STANDARD_PREFIXES) + "\n" + query


def validate_query_syntax(query):
    """Check SPARQL syntax locally before sending to an endpoint.

    Prepends the standard prefixes so queries relying on them (as WDQS
    does implicitly) don't fail on undefined prefixes. Raises
    QuerySyntaxException on a parse error. Note: rdflib parses standard
    SPARQL 1.1, so Blazegraph-specific extensions (e.g. hint:) are
    rejected — acceptable as WDQS moves off Blazegraph.
    """
    try:
        prepareQuery(add_prefixes_to_query(query))
    except Exception as e:
        raise QuerySyntaxException(
            "The SPARQL query could not be parsed. It may contain a syntax "
            "error, or use Blazegraph-specific extensions (such as hint:) "
            "that WDQS is phasing out and are no longer supported. "
            f"Parser error: {e}",
            query=query,
        ) from e


USER_AGENT = (
    "inteGraality (https://integraality.toolforge.org/) "
    f"{requests.utils.default_user_agent()}"
)


class QLeverSparqlQueryEngine(SparqlQueryEngine):
    name = "QLever"

    # A dashboard fires one query per column (times up to three for the
    # no-group and totals rows) back to back, which can trip QLever's rate
    # limiting (HTTP 429) on larger dashboards. Retry those with backoff
    # rather than failing the whole run.
    max_retries = 3
    retry_base_delay = 2  # seconds; doubled on each attempt
    retry_max_delay = 30  # seconds; caps any server-provided Retry-After

    def __init__(self, endpoint="https://qlever.dev/api/wikidata", add_prefixes=True):
        self.endpoint = endpoint
        self._add_prefixes = add_prefixes

    @property
    def ui_url(self):
        return self.endpoint.replace("/api/", "/") + "/"

    def _get_retry_delay(self, response, attempt):
        """Seconds to wait before retrying, honouring Retry-After if numeric."""
        retry_after = response.headers.get("Retry-After", "")
        if retry_after.isdigit():
            delay = int(retry_after)
        else:
            delay = self.retry_base_delay * 2**attempt
        return min(delay, self.retry_max_delay)

    def _get(self, query):
        params = {"query": query}
        headers = {"User-Agent": USER_AGENT}
        for attempt in range(self.max_retries + 1):
            response = requests.get(
                self.endpoint, params=params, headers=headers, timeout=30
            )
            if response.status_code != 429 or attempt == self.max_retries:
                return response
            time.sleep(self._get_retry_delay(response, attempt))

    def _do_select(self, query):
        try:
            if self._add_prefixes:
                query = add_prefixes_to_query(query)

            response = self._get(query)
            if response.status_code == 429:
                raise BackendUnavailableException(
                    "QLever rate-limited this request after retries. "
                    "Please try again later.",
                    query=query,
                )
            response.raise_for_status()

            data = response.json()

            return self._transform_response(data)

        except requests.exceptions.HTTPError as e:
            raise BackendUnavailableException(
                "QLever is not available, please try again later.",
                query=query,
            ) from e

        except requests.exceptions.Timeout:
            raise QueryTimeoutException(
                "QLever timed out when running a SPARQL query. "
                "You might be trying to do something too expensive.",
                query=query,
            )

        except requests.exceptions.RequestException as e:
            # Connection errors, DNS failures, etc. -- the backend is
            # unreachable, not the user's query.
            raise BackendUnavailableException(
                "QLever is not available, please try again later.",
                query=query,
            ) from e

    def _transform_response(self, data):
        """Transform QLever response to expected format."""
        if "results" in data and "bindings" in data["results"]:
            result = []
            for binding in data["results"]["bindings"]:
                row = {}
                for var, value in binding.items():
                    row[var] = value["value"]
                result.append(row)
            return result
        return []


class WdqsV2SparqlQueryEngine(QLeverSparqlQueryEngine):
    """WDQSv2 − QLever backend fronted by wdqs-proxy."""

    name = "Wikidata Query Service v2"

    def __init__(self):
        super().__init__(
            endpoint="https://query-next.wikidata.org/sparql", add_prefixes=False
        )

    @property
    def ui_url(self):
        return "https://query-next.wikidata.org/"


def expand_select_vars(vars_list):
    """Expand a list of SPARQL variables into a SELECT clause with labels.

    ['?entity', '?value'] → '?entity ?entityLabel ?value ?valueLabel'
    """
    return " ".join(f"{var} {var}Label" for var in vars_list)


# Stand-in for an unbound display variable, so label lookups never join on an
# unbound variable. It has no labels, so the ?varLabel stays unbound.
UNBOUND_LABEL_KEY = "<urn:integraality:unbound>"


def _label_key_variable(var):
    """The variable label lookups join on for ?var.

    ?entity is always bound by the selector, so it is used as is. Any other
    display variable (e.g. ?value) may be unbound -- negative drilldowns list
    entities lacking the property -- and an unbound variable on the left of
    an OPTIONAL is compatible with every binding: the label lookup would pair
    the row with every labelled item. Those join on a key that is never
    unbound instead (see get_label_key_projections).
    """
    if var == "?entity":
        return var
    return f"?_{var.lstrip('?')}LabelKey"


def get_label_key_projections(vars_list):
    """SELECT expressions for the inner subquery that bind each label key.

    ['?entity', '?value'] →
    '(COALESCE(?value, <urn:integraality:unbound>) AS ?_valueLabelKey)'
    """
    return " ".join(
        f"(COALESCE({var}, {UNBOUND_LABEL_KEY}) AS {_label_key_variable(var)})"
        for var in vars_list
        if _label_key_variable(var) != var
    )


def get_labels_for_select_vars(vars_list):
    """Derive label-resolution SPARQL from a list of SPARQL variables.

    For each variable, generates OPTIONAL/BIND blocks that resolve
    rdfs:label into a corresponding ?varLabel variable. The lookups join on
    the label keys, so the inner subquery must project
    get_label_key_projections(vars_list).
    """
    lines = []
    for var in vars_list:
        lines.extend(get_label_for_variable(_label_key_variable(var), f"{var}Label"))
    return "\n".join(lines) + "\n"


def get_label_for_variable(subject_variable, output_variable, lang="en"):
    """Generate SPARQL fragment to get label with fallback from given language to 'mul'."""
    variable_base = subject_variable.lstrip("?")
    mul_label = f"?{variable_base}labelMUL"
    lines = [
        "  OPTIONAL {{",
        f"    {subject_variable} rdfs:label {mul_label}.",
        f"    FILTER(lang({mul_label})='mul')",
        "  }}.",
    ]
    if lang == "mul":
        lines.append(f"  BIND({mul_label} AS {output_variable}).")
    else:
        lang_upper = lang.upper()
        lang_label = f"?{variable_base}label{lang_upper}"
        lines.extend(
            [
                "  OPTIONAL {{",
                f"    {subject_variable} rdfs:label {lang_label}.",
                f"    FILTER(lang({lang_label})='{lang}')",
                "  }}.",
                f"  BIND(COALESCE({lang_label}, {mul_label}) AS {output_variable}).",
            ]
        )
    return lines
