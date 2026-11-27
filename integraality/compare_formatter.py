"""Before/after comparison report formatter: wikitext and HTML."""

import collections
import html

from .line import NoGroupGrouping, TotalsGrouping

# ---------------------------------------------------------------------------
# Coverage → colour mapping (ported from {{Integraality cell}})
# ---------------------------------------------------------------------------

# Each entry: (minimum_percentage, background, text_colour)
_COVERAGE_COLOURS = [
    (100, "#084081", "white"),
    (90, "#0868ac", "white"),
    (80, "#2b8cbe", "white"),
    (70, "#4eb3d3", "black"),
    (60, "#7bccc4", "black"),
    (40, "#a8ddb5", "black"),
    (20, "#ccebc5", "black"),
    (1, "#e0f3db", "black"),
    (0, "#f7fcf0", "black"),
]

_SPECIAL = {NoGroupGrouping.MARKER, TotalsGrouping.MARKER}


def coverage_to_style(percentage):
    """Return (background_hex, text_colour) for a coverage percentage."""
    for threshold, bg, fg in _COVERAGE_COLOURS:
        if percentage >= threshold:
            return bg, fg
    return "#f7fcf0", "black"


# ---------------------------------------------------------------------------
# Data helpers
# ---------------------------------------------------------------------------


def _build_snapshot(cells):
    """Convert a list of cell dicts into {grouping_key: {column_key: (count, total)}}."""
    snap = collections.defaultdict(dict)
    for cell in cells:
        snap[cell["grouping_key"]][cell["column_key"]] = (
            cell["count"],
            cell["total"],
        )
    return snap


def _percentage(count, total):
    """Coverage percentage, or 0 if total is falsy."""
    if not total:
        return 0.0
    return round(count / total * 100, 2)


def build_comparison(before_cells, after_cells):
    """Build a comparison dict from two lists of run-cell dicts."""
    before = _build_snapshot(before_cells)
    after = _build_snapshot(after_cells)

    all_groupings = set(before) | set(after)
    regular = sorted(g for g in all_groupings if g not in _SPECIAL)
    ordered_groupings = regular + [
        m for m in (NoGroupGrouping.MARKER, TotalsGrouping.MARKER) if m in all_groupings
    ]

    all_columns = set()
    for snap in (before, after):
        for col_dict in snap.values():
            all_columns.update(col_dict)
    ordered_columns = sorted(all_columns)

    # All columns for a grouping share the same total; take the first found.
    before_counts = {
        gk: next(iter(before.get(gk, {}).values()), (None, None))[1]
        for gk in ordered_groupings
    }
    after_counts = {
        gk: next(iter(after.get(gk, {}).values()), (None, None))[1]
        for gk in ordered_groupings
    }

    return {
        "groupings": ordered_groupings,
        "columns": ordered_columns,
        "before_counts": before_counts,
        "after_counts": after_counts,
        "before": before,
        "after": after,
    }


# ---------------------------------------------------------------------------
# Wikitext: count table
# ---------------------------------------------------------------------------


def _grouping_label_wikitext(gk):
    if gk == TotalsGrouping.MARKER:
        return "'''Totals''' <small>(all items)</small>"
    if gk == NoGroupGrouping.MARKER:
        return "No grouping"
    if gk and gk.startswith("Q") and gk[1:].isdigit():
        return f"{{{{Q|{gk}}}}}"
    return gk or "—"


def count_table_wikitext(
    cmp, date_before, date_after, caption=None, grouping_label=None
):
    """Render the item-count table as wikitext."""
    grouping_header = grouping_label or "Grouping"
    lines = []
    lines.append('{| class="wikitable sortable"')
    if caption:
        lines.append(f"|+ {caption}")
    lines.append("|-")
    lines.append(f"! {grouping_header} !! {date_before} !! {date_after} !! Change")

    for gk in cmp["groupings"]:
        is_totals = gk == TotalsGrouping.MARKER
        b = cmp["before_counts"].get(gk)
        a = cmp["after_counts"].get(gk)
        label = _grouping_label_wikitext(gk)
        b_str = str(b) if b is not None else "—"
        a_str = str(a) if a is not None else "—"

        if b is not None and a is not None:
            diff = a - b
            if diff > 0:
                diff_str = f'<span style="color:green">+&nbsp;{diff}</span>'
            elif diff < 0:
                diff_str = f'<span style="color:red">−&nbsp;{abs(diff)}</span>'
            else:
                diff_str = '<span style="color:gray">0</span>'
        else:
            diff_str = "—"

        opener = '|- class="sortbottom"\n' if is_totals else "|-\n"
        lines.append(opener + f"| {label} || {b_str} || {a_str} || {diff_str}")

    lines.append("|}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Wikitext: coverage table
# ---------------------------------------------------------------------------


def _cell_wikitext(count, total, is_before, is_last_col):
    """Render one before or after coverage cell as wikitext."""
    if count is None or total is None:
        style = (
            "border-right: 2px solid #888;"
            if (not is_before and not is_last_col)
            else ""
        )
        return f'| style="{style}"| —'

    pct = _percentage(count, total)
    bg, fg = coverage_to_style(pct)
    pct_str = f"{pct:.2f}".rstrip("0").rstrip(".") + "%"
    content = (
        f"''{pct_str} <small>({count})</small>''"
        if is_before
        else f"{pct_str} <small>({count})</small>"
    )

    border = (
        "border-right: 2px solid #888;" if (not is_before and not is_last_col) else ""
    )
    style = f"background:{bg};color:{fg};"
    if border:
        style += border
    return f'| style="{style}"| {content}'


def coverage_table_wikitext(
    cmp, date_before, date_after, caption=None, columns=None, grouping_label=None
):
    """Render the per-property coverage table as wikitext."""
    if columns is None:
        columns = cmp["columns"]

    grouping_header = grouping_label or "Grouping"
    lines = []
    lines.append('{| class="wikitable sortable"')
    if caption:
        lines.append(f"|+ {caption}")
    lines.append("|-")

    header_parts = [f"! {grouping_header}"]
    for ck in columns:
        pid = ck.split("/")[0]
        header_parts.append(
            f'! colspan="2" data-sort-type="number"|{{{{Property|{pid}}}}}'
        )
    lines.append("\n".join(header_parts))

    lines.append("|-")
    sub_parts = ['| style="border-right: 2px solid #888;"|']
    for i, ck in enumerate(columns):
        is_last = i == len(columns) - 1
        sub_parts.append(f"| '''''{date_before}'''''")
        border = "" if is_last else "border-right: 2px solid #888;"
        sub_parts.append(f"| style=\"{border}\"| '''{date_after}'''")
    lines.append("\n".join(sub_parts))

    for gk in cmp["groupings"]:
        is_totals = gk == TotalsGrouping.MARKER
        label = _grouping_label_wikitext(gk)
        opener = '|- class="sortbottom"\n' if is_totals else "|-\n"

        row_parts = [opener + f'| style="border-right: 2px solid #888;"| {label}']
        for i, ck in enumerate(columns):
            is_last_col = i == len(columns) - 1
            b_cell = cmp["before"].get(gk, {}).get(ck)
            a_cell = cmp["after"].get(gk, {}).get(ck)
            b_count, b_total = b_cell if b_cell else (None, None)
            a_count, a_total = a_cell if a_cell else (None, None)
            row_parts.append(_cell_wikitext(b_count, b_total, True, is_last_col))
            row_parts.append(_cell_wikitext(a_count, a_total, False, is_last_col))
        lines.append("\n".join(row_parts))

    lines.append("|}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# HTML rendering
# ---------------------------------------------------------------------------


def _grouping_label_html(gk, labels=None):
    if gk == TotalsGrouping.MARKER:
        return "<strong>Totals</strong> <small>(all items)</small>"
    if gk == NoGroupGrouping.MARKER:
        return "No grouping"
    if gk and gk.startswith("Q") and gk[1:].isdigit():
        href = f"https://www.wikidata.org/wiki/{gk}"
        display = html.escape((labels or {}).get(gk, gk))
        return f'<a href="{href}">{display}</a>'
    return html.escape(gk) if gk else "—"


def column_label(ck, labels=None, include_id=False):
    """Human-readable label for a column key like 'P18', 'P136/S!', 'P569/P580'.

    If include_id=True and a label exists, returns 'label (P123)' format.
    """
    labels = labels or {}
    parts = ck.split("/")
    base = parts[0]
    qualifier = parts[1] if len(parts) > 1 else None

    base_label = labels.get(base, base)
    # Include PID if we have a resolved label and include_id is set
    if include_id and base_label != base:
        base_display = f"{base_label} ({base})"
    else:
        base_display = base_label

    if qualifier is None:
        return base_display
    if qualifier.startswith("P") and qualifier[1:].isdigit():
        qual_label = labels.get(qualifier, qualifier)
        if include_id and qual_label != qualifier:
            return f"{base_display} ({qual_label} ({qualifier}))"
        return f"{base_display} ({qual_label})"
    if qualifier == "S!":
        return f"{base_display} (any reference)"
    if qualifier == "S*":
        return f"{base_display} (good reference)"
    if qualifier.startswith("S") and qualifier[1:].isdigit():
        ref_pid = "P" + qualifier[1:]
        ref_label = labels.get(ref_pid, ref_pid)
        if include_id and ref_label != ref_pid:
            return f"{base_display} (ref: {ref_label} ({ref_pid}))"
        return f"{base_display} (ref: {ref_label})"
    return f"{base_display} ({qualifier})"


def count_table_html(
    cmp, date_before, date_after, caption=None, labels=None, grouping_label=None
):
    """Render the count table as an HTML string."""
    grouping_header = html.escape(grouping_label) if grouping_label else "Grouping"
    rows = []
    rows.append('<table class="wikitable sortable table table-bordered table-sm">')
    if caption:
        rows.append(f"<caption>{html.escape(caption)}</caption>")
    rows.append(
        f"<thead><tr>"
        f"<th>{grouping_header}</th>"
        f"<th>{html.escape(date_before)}</th>"
        f"<th>{html.escape(date_after)}</th>"
        f"<th>Change</th>"
        f"</tr></thead><tbody>"
    )
    for gk in cmp["groupings"]:
        is_totals = gk == TotalsGrouping.MARKER
        is_new_grouping = gk not in cmp["before"]
        b = cmp["before_counts"].get(gk)
        a = cmp["after_counts"].get(gk)
        label = _grouping_label_html(gk, labels)
        if is_new_grouping:
            label += ' <small title="New grouping">★</small>'
        b_str = f"{b:,}" if b is not None else "—"
        a_str = f"{a:,}" if a is not None else "—"
        if b is not None and a is not None:
            diff = a - b
            if diff > 0:
                diff_html = f'<span style="color:green">+&nbsp;{diff:,}</span>'
            elif diff < 0:
                diff_html = f'<span style="color:red">−&nbsp;{abs(diff):,}</span>'
            else:
                diff_html = '<span style="color:gray">0</span>'
        else:
            diff_html = "—"
        tr_class = ' class="table-active fw-bold"' if is_totals else ""
        rows.append(
            f"<tr{tr_class}>"
            f"<td>{label}</td>"
            f"<td>{b_str}</td>"
            f"<td>{a_str}</td>"
            f"<td>{diff_html}</td>"
            f"</tr>"
        )
    rows.append("</tbody></table>")
    return "\n".join(rows)


# Separator border for HTML tables (neutral grey instead of red)
_HTML_SEPARATOR = "border-right:2px solid #888"


def coverage_table_html(
    cmp,
    date_before,
    date_after,
    caption=None,
    columns=None,
    labels=None,
    grouping_label=None,
):
    """Render the before/after coverage table as an HTML string."""
    if columns is None:
        columns = cmp["columns"]

    grouping_header = html.escape(grouping_label) if grouping_label else "Grouping"
    rows = []
    rows.append(
        '<table class="wikitable sortable table table-bordered table-sm" style="font-size:0.85em">'
    )
    if caption:
        rows.append(f"<caption>{html.escape(caption)}</caption>")

    header = f"<thead><tr><th>{grouping_header}</th>"
    for ck in columns:
        col_lbl = html.escape(column_label(ck, labels, include_id=True))
        header += f'<th colspan="2" style="text-align:center">{col_lbl}</th>'
    header += "</tr>"

    header += f'<tr><th style="{_HTML_SEPARATOR}"></th>'
    for i, ck in enumerate(columns):
        is_last = i == len(columns) - 1
        border = "" if is_last else _HTML_SEPARATOR
        header += f"<th><em>{html.escape(date_before)}</em></th>"
        header += f'<th style="{border}">{html.escape(date_after)}</th>'
    header += "</tr></thead><tbody>"
    rows.append(header)

    for gk in cmp["groupings"]:
        is_totals = gk == TotalsGrouping.MARKER
        is_new_grouping = gk not in cmp["before"]
        label = _grouping_label_html(gk, labels)
        if is_new_grouping:
            label += ' <small title="New grouping">★</small>'
        tr_class = ' class="table-active fw-bold"' if is_totals else ""
        row = f'<tr{tr_class}><td style="{_HTML_SEPARATOR}">{label}</td>'
        for i, ck in enumerate(columns):
            is_last = i == len(columns) - 1
            b_cell = cmp["before"].get(gk, {}).get(ck)
            a_cell = cmp["after"].get(gk, {}).get(ck)
            row += _cell_html(b_cell, is_before=True, is_last_col=is_last)
            row += _cell_html(a_cell, is_before=False, is_last_col=is_last)
        row += "</tr>"
        rows.append(row)

    rows.append("</tbody></table>")
    return "\n".join(rows)


def _cell_html(cell, is_before, is_last_col):
    if cell is None:
        border = "" if is_last_col else _HTML_SEPARATOR
        style = f"text-align:center;{border}" if not is_before else "text-align:center"
        return f'<td style="{style}">—</td>'

    count, total = cell
    pct = _percentage(count, total)
    bg, fg = coverage_to_style(pct)
    pct_str = f"{pct:.2f}".rstrip("0").rstrip(".") + "%"
    content = (
        f"<em>{pct_str}</em><br><small>({count:,})</small>"
        if is_before
        else f"{pct_str}<br><small>({count:,})</small>"
    )

    border = "" if (is_before or is_last_col) else _HTML_SEPARATOR
    style = f"background:{bg};color:{fg};text-align:center;"
    if border:
        style += border
    return f'<td style="{style}">{content}</td>'


# ---------------------------------------------------------------------------
# HTML: delta-only coverage table
# ---------------------------------------------------------------------------

# Delta magnitude → colour (green for gains, red for drops)
_DELTA_COLOURS = [
    (10, "#2e7d32", "white"),  # +10% or more: dark green
    (5, "#4caf50", "white"),  # +5% to +10%
    (1, "#a5d6a7", "black"),  # +1% to +5%
    (0.01, "#c8e6c9", "black"),  # +0.01% to +1%: light green
    (0, "#f5f5f5", "black"),  # exactly 0: neutral grey
    (-0.01, "#ffcdd2", "black"),  # -0.01% to -1%: light red
    (-1, "#ef9a9a", "black"),  # -1% to -5%
    (-5, "#e57373", "white"),  # -5% to -10%
    (-10, "#c62828", "white"),  # -10% or worse: dark red
]


def _delta_to_style(delta):
    """Return (background_hex, text_colour) for a coverage delta percentage."""
    if delta >= 10:
        return "#2e7d32", "white"
    if delta >= 5:
        return "#4caf50", "white"
    if delta >= 1:
        return "#a5d6a7", "black"
    if delta > 0:
        return "#c8e6c9", "black"
    if delta == 0:
        return "#f5f5f5", "black"
    if delta > -1:
        return "#ffcdd2", "black"
    if delta > -5:
        return "#ef9a9a", "black"
    if delta > -10:
        return "#e57373", "white"
    return "#c62828", "white"


def coverage_delta_table_html(
    cmp,
    date_before,
    date_after,
    caption=None,
    columns=None,
    labels=None,
    grouping_label=None,
):
    """Render the delta-only coverage table as an HTML string."""
    if columns is None:
        columns = cmp["columns"]

    grouping_header = html.escape(grouping_label) if grouping_label else "Grouping"
    rows = []
    rows.append(
        '<table class="wikitable sortable table table-bordered table-sm" style="font-size:0.85em">'
    )
    if caption:
        rows.append(f"<caption>{html.escape(caption)}</caption>")

    header = f"<thead><tr><th>{grouping_header}</th>"
    for ck in columns:
        col_lbl = html.escape(column_label(ck, labels, include_id=True))
        header += f'<th style="text-align:center">{col_lbl}</th>'
    header += "</tr></thead><tbody>"
    rows.append(header)

    for gk in cmp["groupings"]:
        is_totals = gk == TotalsGrouping.MARKER
        is_new_grouping = gk not in cmp["before"]
        label = _grouping_label_html(gk, labels)
        if is_new_grouping:
            label += ' <small title="New grouping">★</small>'
        tr_class = ' class="table-active fw-bold"' if is_totals else ""
        row = f"<tr{tr_class}><td>{label}</td>"
        for ck in columns:
            b_cell = cmp["before"].get(gk, {}).get(ck)
            a_cell = cmp["after"].get(gk, {}).get(ck)
            row += _delta_cell_html(b_cell, a_cell, is_new_grouping)
        row += "</tr>"
        rows.append(row)

    rows.append("</tbody></table>")
    return "\n".join(rows)


def _delta_cell_html(before_cell, after_cell, is_new_grouping=False):
    """Render a single delta cell: shows change with arrow, tooltip for absolutes."""
    if before_cell is None and after_cell is None:
        return '<td style="text-align:center">—</td>'

    b_count, b_total = before_cell if before_cell else (0, 0)
    a_count, a_total = after_cell if after_cell else (0, 0)

    b_pct = _percentage(b_count, b_total) if b_total else None
    a_pct = _percentage(a_count, a_total) if a_total else None

    if b_pct is None and a_pct is None:
        return '<td style="text-align:center">—</td>'

    if a_pct is None:
        # Gone in after
        return '<td style="background:#eee;color:#999;text-align:center" title="Removed">—</td>'

    a_pct_str = f"{a_pct:.2f}".rstrip("0").rstrip(".") + "%"

    if b_pct is None or is_new_grouping:
        # New grouping or no before data — show current coverage, no delta
        bg, fg = coverage_to_style(a_pct)
        return (
            f'<td style="background:{bg};color:{fg};text-align:center">{a_pct_str}</td>'
        )

    delta = round(a_pct - b_pct, 2)
    bg, fg = _delta_to_style(delta)

    if delta > 0:
        arrow = "↑"
        sign = "+"
    elif delta < 0:
        arrow = "↓"
        sign = ""  # negative sign is in the number
    else:
        arrow = ""
        sign = ""

    delta_str = f"{sign}{delta:.2f}".rstrip("0").rstrip(".") + "%"
    if delta == 0:
        delta_str = "0%"

    b_pct_str = f"{b_pct:.2f}".rstrip("0").rstrip(".") + "%"
    tooltip = f"{b_pct_str} → {a_pct_str}"

    return (
        f'<td style="background:{bg};color:{fg};text-align:center" title="{tooltip}">'
        f"{delta_str} {arrow} <small>({a_pct_str})</small></td>"
    )
