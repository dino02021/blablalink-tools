"""Compute a bounded, typed patch for the legacy raid-owned A:L grid."""

from __future__ import annotations

from itertools import groupby
from math import isfinite

from gspread.utils import absolute_range_name, a1_to_rowcol


_RAID_GRID_FIELDS = (
    "properties(defaultFormat(textFormat(foregroundColor,foregroundColorStyle))),"
    "sheets(properties(sheetId,gridProperties),merges,"
    "data(startRow,startColumn,rowMetadata(pixelSize),rowData(values("
    "userEnteredValue,effectiveValue,textFormatRuns,chipRuns,dataSourceFormula,"
    "dataSourceTable,pivotTable,effectiveFormat(textFormat(foregroundColor,foregroundColorStyle))"
    "))))"
)
_RAID_GRID_WIDTH = 12
_UNSUPPORTED = object()


def read_raid_grid(sh, ws, last_row):
    """Read the exact legacy clear rectangle. No formatted-value guessing."""
    return sh.fetch_sheet_metadata(params={
        "ranges": [absolute_range_name(ws.title, f"A2:L{last_row}")],
        "includeGridData": "true",
        "fields": _RAID_GRID_FIELDS,
    })


def _raw_value(value):
    if value is None or value == "":
        return {}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, (int, float)) and isfinite(value):
        return {"numberValue": value}
    if isinstance(value, str):
        return {"stringValue": value}
    raise ValueError("invalid RAW raid value")


def _single_cell(update, last_row):
    address = update["range"].split(":")
    if len(address) != 2 or address[0] != address[1]:
        raise ValueError("unexpected raid value range")
    row, col = a1_to_rowcol(address[0])
    values = update["values"]
    if not (2 <= row <= last_row and 1 <= col <= _RAID_GRID_WIDTH):
        raise ValueError("raid value range exceeds managed rectangle")
    if len(values) != 1 or len(values[0]) != 1:
        raise ValueError("unexpected raid value shape")
    return (row, col), values[0][0]


def _desired_raid_cells(last_row, raw_updates, formula_updates, damage_updates):
    result = {}
    for update in raw_updates:
        pos, value = _single_cell(update, last_row)
        result[pos] = (_raw_value(value), [])
    for update in formula_updates:
        pos, formula = _single_cell(update, last_row)
        if not isinstance(formula, str) or not formula.startswith("=IFERROR(IMAGE("):
            raise ValueError("unrecognized raid image formula")
        result[pos] = ({"formulaValue": formula}, [])
    for pos, text, runs in damage_updates:
        row, col = pos
        if not (2 <= row <= last_row and 1 <= col <= _RAID_GRID_WIDTH):
            raise ValueError("raid damage exceeds managed rectangle")
        result[pos] = ({"stringValue": text}, runs)
    return result


def _rgb(value):
    if not isinstance(value, dict) or set(value) - {"red", "green", "blue", "alpha"}:
        return _UNSUPPORTED
    parts = [value.get(channel, 1 if channel == "alpha" else 0) for channel in ("red", "green", "blue", "alpha")]
    if not all(type(x) in (float, int) and isfinite(x) and 0 <= x <= 1 for x in parts):
        return _UNSUPPORTED
    # Sheets stores 32-bit RGBA; normalize byte-channel values without
    # regarding a genuinely different configured color as equivalent.
    return tuple(round(float(x), 6) for x in parts)


def _color(fmt):
    if not isinstance(fmt, dict):
        return _UNSUPPORTED
    foreground = fmt.get("foregroundColor")
    styled = fmt.get("foregroundColorStyle")
    if styled is None:
        return _rgb(foreground) if foreground is not None else None
    if not isinstance(styled, dict) or set(styled) != {"rgbColor"}:
        return _UNSUPPORTED
    return _rgb(styled["rgbColor"])


def _runs_signature(runs, base):
    if not isinstance(runs, list):
        return _UNSUPPORTED
    prior = base
    prior_index = -1
    result = []
    for run in runs:
        if not isinstance(run, dict) or set(run) - {"startIndex", "format"}:
            return _UNSUPPORTED
        index = run.get("startIndex", 0)
        fmt = run.get("format", {})
        if type(index) is not int or index <= prior_index or not isinstance(fmt, dict):
            return _UNSUPPORTED
        if set(fmt) - {"foregroundColor", "foregroundColorStyle"}:
            # Extra manual rich-text attributes are not part of the legacy
            # output, which sets its complete textFormatRuns list.
            return _UNSUPPORTED
        color = _color(fmt)
        if color is _UNSUPPORTED:
            return _UNSUPPORTED
        color = base if color is None else color
        if color != prior:
            result.append((index, color))
        prior = color
        prior_index = index
    return tuple(result)


def _grid_for_raid(metadata, sheet_id, last_row):
    if not isinstance(metadata, dict):
        raise ValueError("missing raid GridData")
    sheets = metadata.get("sheets")
    if not isinstance(sheets, list) or len(sheets) != 1:
        raise ValueError("ambiguous raid sheet data")
    sheet = sheets[0]
    props = sheet["properties"]
    grid_props = props["gridProperties"]
    if props["sheetId"] != sheet_id or grid_props["rowCount"] < last_row or grid_props["columnCount"] < _RAID_GRID_WIDTH:
        raise ValueError("raid grid bounds differ")
    data = sheet["data"]
    if not isinstance(data, list) or len(data) != 1:
        raise ValueError("ambiguous raid range data")
    block = data[0]
    if block.get("startRow", 0) != 1 or block.get("startColumn", 0) != 0:
        raise ValueError("incorrect raid range origin")
    row_meta = block.get("rowMetadata")
    if not isinstance(row_meta, list) or len(row_meta) != last_row - 1:
        raise ValueError("partial raid row metadata")

    # Sheets omits trailing empty RowData (and empty trailing cells).
    rows = block.get("rowData")
    if not isinstance(rows, list) or not 0 < len(rows) <= last_row - 1:
        raise ValueError("wrong raid row data shape")

    merged_non_anchors = set()
    for merge in sheet.get("merges", []):
        if merge.get("sheetId", 0) != sheet_id:
            raise ValueError("wrong raid merge sheet")
        sr, er = merge.get("startRowIndex", 0), merge["endRowIndex"]
        sc, ec = merge.get("startColumnIndex", 0), merge["endColumnIndex"]
        if not (0 <= sr < er and 0 <= sc < ec):
            raise ValueError("invalid raid merge")
        if er <= 1 or sr >= last_row or sc >= _RAID_GRID_WIDTH:
            continue
        if sr < 1 or er > last_row or ec > _RAID_GRID_WIDTH:
            raise ValueError("partial merge across raid ownership boundary")
        for r in range(sr, er):
            for c in range(sc, ec):
                if (r, c) != (sr, sc):
                    merged_non_anchors.add((r + 1, c + 1))
    return rows, row_meta, merged_non_anchors


def _readable_cell(cell):
    if not isinstance(cell, dict):
        return False
    if any(cell.get(key) for key in ("chipRuns", "dataSourceTable", "pivotTable")):
        return False
    typed = cell.get("userEnteredValue", {})
    if not isinstance(typed, dict):
        return False
    if not typed and cell.get("effectiveValue"):
        # A spill/output driven by data outside this bounds is not owned.
        return False
    if len(typed) > 1:
        return False
    for key, value in typed.items():
        if key == "numberValue" and (type(value) not in (int, float) or not isfinite(value)):
            return False
        if key == "boolValue" and type(value) is not bool:
            return False
        if key in {"stringValue", "formulaValue"} and type(value) is not str:
            return False
        if key not in {"numberValue", "boolValue", "stringValue", "formulaValue"}:
            return False
    data_source = cell.get("dataSourceFormula")
    if data_source:
        # Current Sheets exposes a no-source execution-status object even
        # for plain IMAGE formulas. Never reclassify a connected sheet.
        formula = typed.get("formulaValue", "")
        if not (
            isinstance(data_source, dict)
            and set(data_source) == {"dataExecutionStatus"}
            and formula.startswith("=IFERROR(IMAGE(")
        ):
            return False
    return True


def _typed_equal(current, desired):
    # Don't accept Python's bool == int equality for explicit typed values.
    if current == {"stringValue": ""}:
        current = {}
    if current.keys() != desired.keys():
        return False
    return all(current[k] == desired[k] for k in desired)


def _matches_cell(cell, desired, runs, default_color):
    if not _typed_equal(cell.get("userEnteredValue", {}), desired):
        return False
    current_runs = cell.get("textFormatRuns", [])
    if not runs:
        return not current_runs
    effective_format = cell.get("effectiveFormat", {}).get("textFormat", {})
    base = _color(effective_format)
    if base is None:
        base = default_color
    if base is _UNSUPPORTED:
        return False
    have = _runs_signature(current_runs, base)
    want = _runs_signature(runs, base)
    return have is not _UNSUPPORTED and want is not _UNSUPPORTED and have == want


def _range_patch(sheet_id, row, cells):
    """Emit only changed contiguous runs; do not rewrite unchanged cells."""
    for _group, pairs in groupby(enumerate(cells), lambda v: v[1][0] - v[0]):
        group = [pair for _, pair in pairs]
        start_col = group[0][0]
        yield {"updateCells": {
            "start": {"sheetId": sheet_id, "rowIndex": row - 1, "columnIndex": start_col - 1},
            "rows": [{"values": [cell for _, cell in group]}],
            "fields": "userEnteredValue,textFormatRuns",
        }}


def build_raid_sheet_patch(metadata, sheet_id, last_row, raw_updates, formula_updates, damage_updates, row_heights):
    """Return changed-cell + height requests, or None for the old guarded path."""
    try:
        desired = _desired_raid_cells(last_row, raw_updates, formula_updates, damage_updates)
        rows, row_meta, merged_non_anchors = _grid_for_raid(metadata, sheet_id, last_row)
        default_format = metadata.get("properties", {}).get("defaultFormat", {}).get("textFormat", {})
        default_color = _color(default_format)
        if default_color is None:
            # If the response doesn't declare a default, don't infer a
            # missing damage run's color from an unspecified theme.
            default_color = _UNSUPPORTED
        if any(type(row) is not int or not 2 <= row <= last_row or type(px) is not int or px <= 0
               for row, px in row_heights.items()):
            return None

        requests = []
        for row in range(2, last_row + 1):
            current = rows[row - 2].get("values", []) if row - 2 < len(rows) else []
            if not isinstance(current, list) or len(current) > _RAID_GRID_WIDTH:
                return None
            changed = []
            for col in range(1, _RAID_GRID_WIDTH + 1):
                value, runs = desired.get((row, col), ({}, []))
                cell = current[col - 1] if col - 1 < len(current) else {}
                if not _readable_cell(cell):
                    return None
                if (row, col) in merged_non_anchors:
                    if value or runs or cell.get("userEnteredValue") or cell.get("textFormatRuns"):
                        return None
                    continue
                if not _matches_cell(cell, value, runs, default_color):
                    out_cell = {"userEnteredValue": value} if value else {}
                    if runs:
                        out_cell["textFormatRuns"] = runs
                    changed.append((col, out_cell))
            requests.extend(_range_patch(sheet_id, row, changed))

            if row in row_heights:
                current_height = row_meta[row - 2].get("pixelSize")
                if type(current_height) is not int or current_height <= 0:
                    return None
                if current_height != row_heights[row]:
                    requests.append({"updateDimensionProperties": {
                        "range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": row - 1, "endIndex": row},
                        "properties": {"pixelSize": row_heights[row]},
                        "fields": "pixelSize",
                    }})
        return requests
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, OverflowError):
        return None
