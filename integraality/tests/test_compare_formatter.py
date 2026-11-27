"""Tests for compare_formatter."""

import unittest

from integraality.compare_formatter import (
    build_comparison,
    column_label,
    count_table_html,
    count_table_wikitext,
    coverage_delta_table_html,
    coverage_table_html,
    coverage_table_wikitext,
    coverage_to_style,
)
from integraality.line import NoGroupGrouping, TotalsGrouping


class CoverageToStyleTest(unittest.TestCase):
    def test_full_coverage(self):
        self.assertEqual(coverage_to_style(100), ("#084081", "white"))

    def test_zero_coverage(self):
        self.assertEqual(coverage_to_style(0), ("#f7fcf0", "black"))

    def test_between_thresholds(self):
        # 55% falls in the 40–60 band, not 60–70
        self.assertEqual(coverage_to_style(55), ("#a8ddb5", "black"))

    def test_at_threshold_boundary(self):
        # 90% should land on exactly the 90 entry, not the 80 one
        self.assertEqual(coverage_to_style(90), ("#0868ac", "white"))


class BuildComparisonTest(unittest.TestCase):
    def _cells(self, grouping_key, column_key, count, total):
        return {
            "grouping_key": grouping_key,
            "column_key": column_key,
            "count": count,
            "total": total,
        }

    def setUp(self):
        self.before_cells = [
            self._cells("Q183", "P18", 100, 500),
            self._cells("Q183", "P625", 200, 500),
            self._cells(TotalsGrouping.MARKER, "P18", 150, 1000),
        ]
        self.after_cells = [
            self._cells("Q183", "P18", 120, 600),
            self._cells("Q183", "P625", 220, 600),
            self._cells("Q38", "P18", 50, 300),
            self._cells(TotalsGrouping.MARKER, "P18", 200, 1200),
        ]
        self.cmp = build_comparison(self.before_cells, self.after_cells)

    def test_groupings_union(self):
        self.assertIn("Q183", self.cmp["groupings"])
        self.assertIn("Q38", self.cmp["groupings"])

    def test_totals_last(self):
        self.assertEqual(self.cmp["groupings"][-1], TotalsGrouping.MARKER)

    def test_columns_union(self):
        self.assertIn("P18", self.cmp["columns"])
        self.assertIn("P625", self.cmp["columns"])

    def test_before_cell_data(self):
        self.assertEqual(self.cmp["before"]["Q183"]["P18"], (100, 500))

    def test_after_cell_data(self):
        self.assertEqual(self.cmp["after"]["Q183"]["P18"], (120, 600))

    def test_new_grouping_absent_in_before(self):
        self.assertNotIn("Q38", self.cmp["before"])

    def test_before_counts(self):
        self.assertEqual(self.cmp["before_counts"]["Q183"], 500)

    def test_after_counts(self):
        self.assertEqual(self.cmp["after_counts"]["Q183"], 600)

    def test_no_group_ordering(self):
        cells = [
            self._cells(NoGroupGrouping.MARKER, "P18", 10, 100),
            self._cells("Q183", "P18", 80, 100),
            self._cells(TotalsGrouping.MARKER, "P18", 90, 100),
        ]
        cmp = build_comparison(cells, cells)
        groupings = cmp["groupings"]
        self.assertEqual(groupings[-1], TotalsGrouping.MARKER)
        self.assertIn(NoGroupGrouping.MARKER, groupings)
        self.assertLess(
            groupings.index(NoGroupGrouping.MARKER),
            groupings.index(TotalsGrouping.MARKER),
        )


class CountTableWikitextTest(unittest.TestCase):
    def setUp(self):
        cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
            {
                "grouping_key": TotalsGrouping.MARKER,
                "column_key": "P18",
                "count": 100,
                "total": 500,
            },
        ]
        self.cmp = build_comparison(cells, cells)

    def test_contains_grouping(self):
        wt = count_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("Q|Q183", wt)

    def test_contains_dates(self):
        wt = count_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("2021-05-03", wt)
        self.assertIn("2021-05-18", wt)

    def test_zero_diff_muted(self):
        wt = count_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("gray", wt)

    def test_positive_diff_green(self):
        before = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 100}
        ]
        after = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 200}
        ]
        cmp = build_comparison(before, after)
        wt = count_table_wikitext(cmp, "2021-05-03", "2021-05-18")
        self.assertIn("green", wt)

    def test_negative_diff_red(self):
        before = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 200}
        ]
        after = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 100}
        ]
        cmp = build_comparison(before, after)
        wt = count_table_wikitext(cmp, "2021-05-03", "2021-05-18")
        self.assertIn("red", wt)

    def test_caption(self):
        wt = count_table_wikitext(
            self.cmp, "2021-05-03", "2021-05-18", caption="Museums"
        )
        self.assertIn("|+ Museums", wt)

    def test_wikitable_class(self):
        wt = count_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn('class="wikitable sortable"', wt)


class CoverageTableWikitextTest(unittest.TestCase):
    def setUp(self):
        self.before_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
            {"grouping_key": "Q183", "column_key": "P625", "count": 400, "total": 500},
        ]
        self.after_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 120, "total": 600},
            {"grouping_key": "Q183", "column_key": "P625", "count": 480, "total": 600},
        ]
        self.cmp = build_comparison(self.before_cells, self.after_cells)

    def test_property_header(self):
        wt = coverage_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("{{Property|P18}}", wt)
        self.assertIn("{{Property|P625}}", wt)

    def test_colspan_2(self):
        wt = coverage_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn('colspan="2"', wt)

    def test_grey_border(self):
        wt = coverage_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("border-right: 2px solid #888", wt)

    def test_before_italic(self):
        wt = coverage_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("''", wt)

    def test_inline_colour(self):
        wt = coverage_table_wikitext(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("background:#", wt)

    def test_column_filter(self):
        wt = coverage_table_wikitext(
            self.cmp, "2021-05-03", "2021-05-18", columns=["P18"]
        )
        self.assertIn("P18", wt)
        self.assertNotIn("P625", wt)

    def test_missing_cell_shown_as_dash(self):
        before = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 100}
        ]
        after = [
            {"grouping_key": "Q183", "column_key": "P625", "count": 10, "total": 100}
        ]
        cmp = build_comparison(before, after)
        wt = coverage_table_wikitext(cmp, "2021-05-03", "2021-05-18")
        self.assertIn("—", wt)

    def test_last_after_column_has_no_grey_border(self):
        # With 2 columns, only P18's "after" cell gets the separator border —
        # P625's "after" cell is last and must not have a trailing border.
        cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 10, "total": 100},
            {"grouping_key": "Q183", "column_key": "P625", "count": 80, "total": 100},
        ]
        cmp = build_comparison(cells, cells)
        wt = coverage_table_wikitext(cmp, "2021-05-03", "2021-05-18")
        # Exactly one data cell should carry the grey separator (P18's "after" cell).
        data_cells_with_border = [
            line
            for line in wt.split("\n")
            if "background:" in line and "border-right: 2px solid #888" in line
        ]
        self.assertEqual(len(data_cells_with_border), 1)


class CountTableHtmlTest(unittest.TestCase):
    def setUp(self):
        cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
        ]
        self.cmp = build_comparison(cells, cells)

    def test_contains_table_tag(self):
        html = count_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("<table", html)
        self.assertIn("</table>", html)

    def test_dates_in_header(self):
        html = count_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("2021-05-03", html)
        self.assertIn("2021-05-18", html)


class CoverageTableHtmlTest(unittest.TestCase):
    def setUp(self):
        self.before_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
        ]
        self.after_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 120, "total": 600},
        ]
        self.cmp = build_comparison(self.before_cells, self.after_cells)

    def test_contains_table_tag(self):
        html = coverage_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("<table", html)

    def test_inline_background(self):
        html = coverage_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("background:#", html)

    def test_before_italic(self):
        html = coverage_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("<em>", html)

    def test_separator_border(self):
        html = coverage_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("border-right:2px solid #888", html)


class ColumnLabelTest(unittest.TestCase):
    def test_plain_property_no_labels(self):
        self.assertEqual(column_label("P18"), "P18")

    def test_plain_property_with_label(self):
        self.assertEqual(column_label("P18", {"P18": "image"}), "image")

    def test_qualifier_pid_resolved(self):
        self.assertEqual(
            column_label("P569/P580", {"P569": "date of birth", "P580": "start time"}),
            "date of birth (start time)",
        )

    def test_qualifier_pid_unresolved(self):
        self.assertEqual(column_label("P569/P580"), "P569 (P580)")

    def test_any_reference(self):
        self.assertEqual(
            column_label("P18/S!", {"P18": "image"}), "image (any reference)"
        )

    def test_good_reference(self):
        self.assertEqual(
            column_label("P18/S*", {"P18": "image"}), "image (good reference)"
        )

    def test_specific_reference_resolved(self):
        self.assertEqual(
            column_label("P18/S248", {"P18": "image", "P248": "stated in"}),
            "image (ref: stated in)",
        )

    def test_specific_reference_unresolved(self):
        self.assertEqual(column_label("P18/S248"), "P18 (ref: P248)")

    def test_unknown_suffix_passthrough(self):
        self.assertEqual(column_label("P18/X99"), "P18 (X99)")

    def test_include_id_adds_pid_when_label_resolved(self):
        self.assertEqual(
            column_label("P18", {"P18": "image"}, include_id=True), "image (P18)"
        )

    def test_include_id_no_change_when_unresolved(self):
        self.assertEqual(column_label("P18", {}, include_id=True), "P18")


class CoverageDeltaTableHtmlTest(unittest.TestCase):
    def setUp(self):
        self.before_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
        ]
        self.after_cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 150, "total": 500},
        ]
        self.cmp = build_comparison(self.before_cells, self.after_cells)

    def test_contains_table_tag(self):
        html = coverage_delta_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("<table", html)
        self.assertIn("</table>", html)

    def test_shows_delta_with_arrow(self):
        html = coverage_delta_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("↑", html)
        self.assertIn("+10%", html)

    def test_no_colspan_single_column_per_property(self):
        html = coverage_delta_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertNotIn('colspan="2"', html)

    def test_tooltip_shows_before_after(self):
        html = coverage_delta_table_html(self.cmp, "2021-05-03", "2021-05-18")
        self.assertIn("title=", html)
        self.assertIn("20%", html)  # before
        self.assertIn("30%", html)  # after

    def test_negative_delta_shows_down_arrow(self):
        before = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 150, "total": 500}
        ]
        after = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500}
        ]
        cmp = build_comparison(before, after)
        html = coverage_delta_table_html(cmp, "2021-05-03", "2021-05-18")
        self.assertIn("↓", html)

    def test_zero_delta_no_arrow(self):
        cells = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500}
        ]
        cmp = build_comparison(cells, cells)
        html = coverage_delta_table_html(cmp, "2021-05-03", "2021-05-18")
        self.assertIn("0%", html)
        self.assertNotIn("↑", html)
        self.assertNotIn("↓", html)

    def test_new_grouping_star_on_label_not_cells(self):
        before = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500}
        ]
        after = [
            {"grouping_key": "Q183", "column_key": "P18", "count": 100, "total": 500},
            {"grouping_key": "Q38", "column_key": "P18", "count": 50, "total": 100},
        ]
        cmp = build_comparison(before, after)
        html = coverage_delta_table_html(cmp, "2021-05-03", "2021-05-18")
        # Star should appear once (on the grouping label for Q38)
        self.assertEqual(html.count("★"), 1)
        # Star should be in a td with the grouping link, not in a coverage cell
        self.assertIn('title="New grouping">★</small>', html)


if __name__ == "__main__":
    unittest.main()
