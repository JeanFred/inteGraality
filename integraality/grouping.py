"""Grouping configuration and types."""

import collections
import logging
import re

from .error_category import ErrorCategory
from .grouping_link import GroupingLinkMaker, IdGroupingLink
from .line import ItemGrouping, SitelinkGrouping, UnknownValueGrouping, YearGrouping
from .sparql_utils import UNKNOWN_VALUE_PREFIX

logger = logging.getLogger("integraality.update")


class UnsupportedGroupingConfigurationException(Exception):
    pass


class EmptyGroupingException(Exception):
    """The grouping/predicate query ran fine but returned nothing.

    In inteGraality a dashboard exists to group along a dimension, so no
    groupings (or no values for the predicate) means the selector or grouping
    predicate is misconfigured -- a config problem the user must fix, not a
    query failure or a transient hiccup.

    Deliberately standalone, not a ConfigException subclass: ConfigException is
    a *static* fault (the config text itself is malformed, detectable without
    querying), whereas this is *dynamic* -- the config parsed and the query ran,
    but the live data came back empty. Same remedy (fix the selector/predicate),
    hence the same CONFIG category, but a different nature, so a different
    type."""

    error_category = ErrorCategory.CONFIG

    def __init__(self, message, query):
        super().__init__(message)
        self.query = query


class AbstractGroupingType:
    """Base class for grouping type strategies."""

    line_type = None

    def get_grouping_selector(self, predicate):
        raise NotImplementedError

    def get_info_query_link_type(self, grouping_link_type):
        return grouping_link_type

    def post_process(self, groupings):
        return groupings

    @staticmethod
    def parse_groupings(groupings_string):
        raise NotImplementedError

    @staticmethod
    def get_values_clause(explicit_groupings):
        raise NotImplementedError


class ItemGroupingType(AbstractGroupingType):
    line_type = ItemGrouping

    def get_grouping_selector(self, predicate):
        return [f"  ?entity {predicate} ?grouping ."]

    @staticmethod
    def parse_groupings(groupings_string):
        return [
            g.strip()
            for g in groupings_string.split(",")
            if re.match(r"^Q\d+$", g.strip())
        ]

    @staticmethod
    def get_values_clause(explicit_groupings):
        if not explicit_groupings:
            return []
        values = " ".join([f"wd:{g}" for g in explicit_groupings])
        return [f"  VALUES ?grouping {{ {values} }}"]


class YearGroupingType(AbstractGroupingType):
    line_type = YearGrouping
    MAX_GROUPINGS = 100

    def get_grouping_selector(self, predicate):
        return [
            f"  ?entity {predicate} ?date .",
            "  BIND(YEAR(?date) as ?grouping) .",
        ]

    def get_info_query_link_type(self, grouping_link_type):
        # Integer years have no rdfs:label to look up.
        return IdGroupingLink(grouping_link_type.template)

    def post_process(self, groupings):
        return self._rebin_if_needed(groupings)

    def _rebin_if_needed(self, groupings):
        """Rebin year groupings to a coarser resolution if there are too many."""
        keys = [key for key, g in groupings.items() if isinstance(g, YearGrouping)]

        time_span = 1
        while len({int(key) // time_span for key in keys}) > self.MAX_GROUPINGS:
            time_span *= 10

        if time_span == 1:
            return groupings

        rebinned = collections.OrderedDict()

        for key, grouping in groupings.items():
            if not isinstance(grouping, YearGrouping):
                rebinned[key] = grouping
                continue

            new_title = str((int(grouping.title) // time_span) * time_span)
            grouping_link = grouping.grouping_link
            if grouping_link and grouping.title != new_title:
                grouping_link = grouping_link.replace(grouping.title, new_title)
            new_grouping = YearGrouping(
                title=new_title,
                count=grouping.count,
                cells=grouping.cells.copy(),
                grouping_link=grouping_link,
                higher_grouping=grouping.higher_grouping,
                time_span=time_span,
            )
            rebinned_key = new_grouping.get_key()

            if rebinned_key in rebinned:
                rebinned[rebinned_key].count += grouping.count
                for cell_key, cell_value in grouping.cells.items():
                    rebinned[rebinned_key].cells[cell_key] = (
                        rebinned[rebinned_key].cells.get(cell_key, 0) + cell_value
                    )
            else:
                rebinned[rebinned_key] = new_grouping

        return rebinned

    @staticmethod
    def parse_groupings(groupings_string):
        return [
            int(g.strip()) for g in groupings_string.split(",") if g.strip().isdigit()
        ]

    @staticmethod
    def get_values_clause(explicit_groupings):
        if not explicit_groupings:
            return []
        values = " ".join([str(g) for g in explicit_groupings])
        return [f"  VALUES ?grouping {{ {values} }}"]


class SitelinkGroupingType(AbstractGroupingType):
    line_type = SitelinkGrouping

    def get_grouping_selector(self, predicate):
        return [
            f"  ?entity {predicate} ?sitelink.",
            "  ?sitelink schema:isPartOf ?grouping.",
        ]

    @staticmethod
    def parse_groupings(groupings_string):
        import json
        import os

        current_dir = os.path.dirname(__file__)
        wikiprojects_path = os.path.join(current_dir, "wikiprojects.json")
        with open(wikiprojects_path) as f:
            wikiprojects = json.load(f)
        codes = [g.strip() for g in groupings_string.split(",")]
        return [wikiprojects[code]["url"] for code in codes if code in wikiprojects]

    @staticmethod
    def get_values_clause(explicit_groupings):
        if not explicit_groupings:
            return []
        values = " ".join([f"<{url}>" for url in explicit_groupings])
        return [f"  VALUES ?grouping {{ {values} }}"]


DATATYPE_TO_GROUPING_TYPE = {
    "http://www.w3.org/2001/XMLSchema#dateTime": YearGroupingType,
}


class GroupingConfigurationMaker:
    @staticmethod
    def make(
        grouping_property,
        higher_grouping,
        grouping_threshold,
        base_grouping_link=None,
        explicit_groupings=None,
    ):
        if grouping_property == "schema:about":
            parsed_groupings = (
                SitelinkGroupingType.parse_groupings(explicit_groupings)
                if explicit_groupings
                else None
            )
            return GroupingConfiguration(
                predicate="^schema:about",
                higher_grouping=higher_grouping,
                grouping_threshold=grouping_threshold,
                explicit_groupings=parsed_groupings,
                grouping_type=SitelinkGroupingType(),
            )
        if re.match(r"^P\d+", grouping_property):
            predicate = f"wdt:{grouping_property}"
        else:
            predicate = grouping_property
        return GroupingConfiguration(
            predicate=predicate,
            grouping_link_type=GroupingLinkMaker.make(base_grouping_link),
            higher_grouping=higher_grouping,
            grouping_threshold=grouping_threshold,
            raw_explicit_groupings=explicit_groupings,
        )


class GroupingConfiguration:
    def __init__(
        self,
        predicate,
        higher_grouping=None,
        grouping_link_type=None,
        grouping_threshold=20,
        explicit_groupings=None,
        grouping_type=None,
        raw_explicit_groupings=None,
    ):
        self.predicate = predicate
        self.higher_grouping = higher_grouping
        self.grouping_link_type = grouping_link_type or GroupingLinkMaker.make(None)
        self.grouping_threshold = grouping_threshold
        self.explicit_groupings = explicit_groupings
        self.grouping_type = grouping_type
        self._raw_explicit_groupings = raw_explicit_groupings

    @property
    def line_type(self):
        assert self.grouping_type is not None  # noqa: S101
        return self.grouping_type.line_type

    def __eq__(self, other):
        return (
            self.predicate == other.predicate
            and self.higher_grouping == other.higher_grouping
            and self.grouping_link_type == other.grouping_link_type
            and self.grouping_threshold == other.grouping_threshold
            and self.explicit_groupings == other.explicit_groupings
        )

    def get_predicate(self):
        return self.predicate

    def get_grouping_selector(self):
        assert self.grouping_type is not None  # noqa: S101
        return self.grouping_type.get_grouping_selector(self.get_predicate())

    def post_process(self, groupings):
        assert self.grouping_type is not None  # noqa: S101
        return self.grouping_type.post_process(groupings)

    def format_predicate_html(self):
        if isinstance(self.grouping_type, SitelinkGroupingType):
            return "sitelink"
        match = re.match(r"^wdt:(P\d+)", self.predicate)
        if match:
            prop = match.group(1)
            return f'<a href="https://wikidata.org/wiki/Property:{prop}">{prop}</a>'
        return f"<tt>{self.predicate}</tt>"

    def get_values_clause(self):
        assert self.grouping_type is not None  # noqa: S101
        return self.grouping_type.get_values_clause(self.explicit_groupings)

    def get_grouping_information_query(self, selector_sparql):
        assert self.grouping_type is not None  # noqa: S101
        query = []

        info_link_type = self.grouping_type.get_info_query_link_type(
            self.grouping_link_type
        )
        outer_selects = [
            "?grouping",
            self.get_select_for_higher_grouping(),
            info_link_type.get_select_clause(),
            "?count",
        ]

        inner_selects = ["?grouping", "(COUNT(DISTINCT ?entity) as ?count)"]

        query.extend(
            [
                f"\nSELECT {' '.join([x for x in outer_selects if x])} WHERE {{",
                "  {",
                f"    SELECT {' '.join(inner_selects)} WHERE {{",
                f"      ?entity {selector_sparql} .",
            ]
        )
        query.extend([f"    {line}" for line in self.get_grouping_selector()])
        query.extend([f"    {line}" for line in self.get_values_clause()])
        query.extend(
            [
                "    }",
                "    GROUP BY ?grouping",
                f"    HAVING (?count >= {self.grouping_threshold})",
                "  }",
            ]
        )
        query.extend(self.get_higher_grouping_selector())

        (grouping_link_select, grouping_link_group_by) = (
            info_link_type.get_sparql_fragment()
        )
        query.extend(grouping_link_select)
        query.append("}")

        if self.higher_grouping:
            group_bys = ["?grouping", grouping_link_group_by, "?count"]
            query.append(f"GROUP BY {' '.join([x for x in group_bys if x])}")

        query.extend(
            [
                "ORDER BY DESC(?count)",
                "LIMIT 1000",
                "",
            ]
        )
        return "\n".join(query)

    def get_select_for_higher_grouping(self):
        if self.higher_grouping:
            return "(SAMPLE(?_higher_grouping) as ?higher_grouping)"
        else:
            return ""

    def get_higher_grouping_selector(self):
        if self.higher_grouping:
            return [
                f"  OPTIONAL {{ ?grouping {self.higher_grouping} ?_higher_grouping }}.",
            ]
        else:
            return []

    def _detect_grouping_type(self, selector_sparql, sparql_query_engine):
        """Detect the grouping type by querying the datatype of values."""
        query = (
            f"SELECT (DATATYPE(?value) AS ?datatype) WHERE {{\n"
            f"  ?entity {selector_sparql} .\n"
            f"  ?entity {self.predicate} ?value .\n"
            f"}} LIMIT 1"
        )
        logger.info(
            "Detecting grouping type for %s...",
            self.predicate,
            extra={"query": query, "step_key": "grouping_type"},
        )
        result = sparql_query_engine.select(query)
        if not result:
            raise EmptyGroupingException(
                f"No values found for predicate {self.predicate}, cannot detect grouping type.",
                query=query,
            )
        datatype = result[0].get("datatype", "")
        if not datatype:
            grouping_type = ItemGroupingType()
        else:
            grouping_type_class = DATATYPE_TO_GROUPING_TYPE.get(datatype)
            if not grouping_type_class:
                raise UnsupportedGroupingConfigurationException(
                    f"Predicate {self.predicate} has datatype {datatype} which is not supported."
                )
            grouping_type = grouping_type_class()
        logger.info(
            "Detected grouping type %s for %s",
            type(grouping_type).__name__,
            self.predicate,
            extra={"phase": "end", "step_key": "grouping_type"},
        )
        return grouping_type

    def _copy_with(self, *, grouping_type, explicit_groupings):
        clone = GroupingConfiguration(
            predicate=self.predicate,
            higher_grouping=self.higher_grouping,
            grouping_link_type=self.grouping_link_type,
            grouping_threshold=self.grouping_threshold,
            explicit_groupings=explicit_groupings,
            grouping_type=grouping_type,
            raw_explicit_groupings=self._raw_explicit_groupings,
        )
        return clone

    def with_resolved_type(self, selector_sparql, sparql_query_engine):
        """Return a GroupingConfiguration with its grouping type resolved.

        Value-returning (no mutation of self): if the type is already known the
        same instance is returned; otherwise the type is detected via SPARQL and
        a new instance carrying it (and any parsed explicit groupings) is
        returned. Callers must resolve before caching or building a
        PropertyStatistics, so a cache hit needs no live detection query.
        """
        if self.grouping_type is not None:
            return self
        grouping_type = self._detect_grouping_type(selector_sparql, sparql_query_engine)
        return self.with_grouping_type(grouping_type)

    def with_grouping_type(self, grouping_type):
        """Return a copy carrying ``grouping_type`` (already-known or cached).

        The type-dependent explicit-groupings parse happens here, so the caller
        need not know whether the type came from detection or a cache.
        """
        explicit_groupings = self.explicit_groupings
        if self._raw_explicit_groupings:
            explicit_groupings = grouping_type.parse_groupings(
                self._raw_explicit_groupings
            )
        return self._copy_with(
            grouping_type=grouping_type, explicit_groupings=explicit_groupings
        )

    def get_grouping_information(self, selector_sparql, sparql_query_engine):
        """
        Get all groupings and their counts.

        :return: List of Grouping objects
        """
        query = self.get_grouping_information_query(selector_sparql)
        groupings = collections.OrderedDict()

        # select() raises cause-specific exceptions (QueryTimeoutException,
        # BackendUnavailableException, QuerySyntaxException) -- let them
        # propagate with their true category rather than re-wrapping every
        # failure as a WDQS timeout (which also mislabelled QLever errors).
        queryresult = sparql_query_engine.select(query)

        if not queryresult:
            raise EmptyGroupingException(
                "No groupings found. This usually means the selector or "
                "grouping predicate matches nothing -- please investigate the "
                "'all groupings' debug query in the dashboard header.",
                query=query,
            )

        unknown_value_count = 0

        for resultitem in queryresult:
            if not resultitem.get("grouping") or resultitem.get("grouping").startswith(
                UNKNOWN_VALUE_PREFIX
            ):
                unknown_value_count += int(resultitem.get("count"))

            else:
                qid = resultitem.get("grouping").replace(
                    "http://www.wikidata.org/entity/", ""
                )
                if self.higher_grouping:
                    value = resultitem.get("higher_grouping")
                    if value:
                        value = value.replace("http://www.wikidata.org/entity/", "")
                    else:
                        value = ""
                    higher_grouping = value
                else:
                    higher_grouping = None

                grouping_link = self.grouping_link_type.resolve(qid, resultitem)

                property_grouping = self.line_type(
                    title=qid,
                    count=int(resultitem.get("count")),
                    grouping_link=grouping_link,
                    higher_grouping=higher_grouping,
                )
                groupings[property_grouping.get_key()] = property_grouping

        if unknown_value_count:
            unknown_link = self.grouping_link_type.resolve("UNKNOWN_VALUE", {})
            unknown_value_grouping = UnknownValueGrouping(
                unknown_value_count, grouping_link=unknown_link
            )
            groupings[unknown_value_grouping.get_key()] = unknown_value_grouping

        return groupings
