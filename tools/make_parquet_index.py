#!/usr/bin/env python3
"""Write a `cng-pqidx/1.0` index of a published part's Parquet footer.

A wide Parquet footer is disproportionately expensive to read. A Collection 1
year part is 6.3 GB with a 7.9 MB footer -- 825 row groups x 61 leaf columns
of thrift -- and a client that wants nine of those columns has to read all of
it, in three sequential requests, before it can plan a single range read. The
index carries only the slice of the footer such a client needs: the pruned
schema, the per-row-group byte range of each covered column chunk, the
statistics that decide which row groups to read, and the geometry column's
per-row-group bounding box. Measured on `year=2025/items.parquet`: 0.46 MB
against 7.9 MB, in one request.

It is the same mechanism as this repo's own `<stem>.idx.json` search sidecar
(tools/make_search_sidecar.mjs, read by apps/explorer/search.js), with three
things that one does not have: a versioned self-describing envelope, a
columnar layout that is small *uncompressed* (data.source.coop serves JSON
with `no-transform`, so nothing on the wire is gzipped), and a binding to the
file it describes -- `byte_length` plus `last_modified` -- so a client can
tell a stale index from a current one and fall back to the footer instead of
reading at the wrong offsets.

The format is a draft, and it lives in another repository:
cholmes/cng-map-widgets, `spec-draft/parquet-sidecar.md`. Section numbers
quoted below are that document's. The reference reader is that repo's
`packages/extract-core/src/parquet-index.js`; the reference generator is its
`tools/make-parquet-index.mjs`, which can `--check` whatever this writes.

    python3 tools/make_parquet_index.py <part.parquet | https URL>...
    python3 tools/make_parquet_index.py part.parquet --collection sentinel-2-c1-l2a
    python3 tools/make_parquet_index.py https://.../items.parquet --out /tmp/x.json
    python3 tools/make_parquet_index.py part.parquet --check part.pqidx.json

Options:

    --collection NAME     take --columns and --stats from s2_collections
                          (index_columns / index_stats). The default, so the
                          pipeline cannot drift from the published shape.
    --columns a,b,c       override: top-level columns to cover.
    --stats a,b           override: columns to carry min/max/null_count for.
    --geometry COL        the column whose per-row-group bbox to carry.
                          Default: the one covered column whose chunks carry
                          native GeospatialStatistics.
    --out PATH            default <stem>.pqidx.json beside the input, or in
                          $PWD for a URL. Requires exactly one input.
    --indent              pretty-print. For reading, never for publication.
    --check PATH          validate an existing index against the real footer
                          of the given source instead of writing one.

Why Python and DuckDB rather than Node and hyparquet, which is what the
reference generator and `make_search_sidecar.mjs` use: every other tool here
is Python, and `duckdb` with `httpfs` is already installed by every workflow
that writes a part, so the daily refresh can index the live parts it rewrites
without a second toolchain in the runner. The cost is that DuckDB renders a
column's `logical_type` as a string rather than handing back the parsed
thrift struct, so `logical_type()` below has to read that rendering. It
refuses anything it does not recognise rather than dropping the field: a
dropped `GEOMETRY` logical type would silently stop a client decoding WKB
(section 2), which is exactly the kind of quiet wrong answer an index must
not be able to publish.

A file with no row groups -- the zero-row live part a fold or a consolidation
leaves behind -- gets no index. There is nothing to plan, and the format has
no shape for it: every array in `columns[]` is parallel to the row groups, so
an empty document would be a document about nothing. `write_index_for_part`
returns None for one, and make_items.py then declares no index asset.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent))
import s2_collections as cols  # noqa: E402
# `INDEX_SPEC` (the one `spec` value this writes and `--check` accepts,
# section 6.1) and `INDEX_SUFFIX` (what a published index is named, beside
# the part it describes) live in s2_collections, which is stdlib only --
# tools/upload_data.py needs the suffix and runs in a CI job with no
# duckdb. Re-exported here because this module is where they are about.
from s2_collections import (  # noqa: E402
    INDEX_SPEC, INDEX_SUFFIX, CollectionConfig,
)
from s2_schema import USER_AGENT  # noqa: E402

GENERATOR = "s2-catalog-make-parquet-index/1.0"

UA = {"User-Agent": USER_AGENT}

# Section 11 warns when a document is more than 5% of the footer it replaces.
# Section 17 records that the threshold is the wrong shape -- it fires on the
# format's own primary example, where the index is still 17x smaller than the
# footer and, which is what the latency turns on, one request instead of
# three. 25% is that section's proposal, and the number this uses. A
# deliberate deviation from the draft, not an oversight.
SIZE_WARN_FRACTION = 0.25

# Physical types whose statistics are a plain number.
_INT_TYPES = {"INT32", "INT64"}
_FLOAT_TYPES = {"FLOAT", "DOUBLE"}
# Converted types that make a BYTE_ARRAY's statistics a string.
_STRING_CONVERTED = {"UTF8", "ENUM", "JSON", "BSON"}
# Converted types that make an integer column's statistics an instant.
_TIMESTAMP_CONVERTED = {"TIMESTAMP_MILLIS", "TIMESTAMP_MICROS", "TIMESTAMP_NANOS"}


class IndexError_(Exception):
    """A document, or a request for one, this module cannot work with."""


# ---------------------------------------------------------------------------
# Reading the source: byte length, footer length and Last-Modified
# ---------------------------------------------------------------------------

def is_url(location: str) -> bool:
    return location.startswith(("http://", "https://"))


def _footer_length(trailer: bytes) -> int:
    """The footer's byte length from a Parquet file's last 8 bytes.

    The trailer is a 4-byte little-endian length of the thrift metadata
    followed by the magic `PAR1`; the footer is that metadata plus these 8
    bytes, which is what `file.footer_length` means (section 6.2) and what
    the generator's size warning compares against.
    """
    if len(trailer) != 8 or trailer[4:] != b"PAR1":
        raise IndexError_("not a Parquet file: the last 8 bytes are not <length>PAR1")
    return int.from_bytes(trailer[:4], "little") + 8


def source_facts(location: str) -> dict:
    """`byte_length`, `footer_length` and `last_modified` for one source.

    Over HTTPS this is a single ranged GET of the last 8 bytes: the response's
    `Content-Range` carries the file's total length, its `Last-Modified` the
    binding, and its body the footer length. A HEAD would be one request too,
    but an unreliable one -- GitHub Pages answers it with the length of the
    gzip encoding, and the footer is then looked for in the wrong place.
    """
    if not is_url(location):
        path = Path(location)
        size = path.stat().st_size
        with path.open("rb") as fh:
            fh.seek(-8, 2)
            trailer = fh.read(8)
        return {"byte_length": size, "footer_length": _footer_length(trailer),
                "last_modified": None}
    request = urllib.request.Request(
        location, headers={**UA, "Range": "bytes=-8"})
    with urllib.request.urlopen(request, timeout=60) as response:
        content_range = response.headers.get("Content-Range")
        last_modified = response.headers.get("Last-Modified")
        trailer = response.read()
    if not content_range or "/" not in content_range:
        raise IndexError_(
            f"{location}: the range request returned no Content-Range, so the "
            f"file's byte length is unknown")
    return {"byte_length": int(content_range.rsplit("/", 1)[1]),
            "footer_length": _footer_length(trailer),
            "last_modified": last_modified}


def connect(location: str) -> duckdb.DuckDBPyConnection:
    """A connection that renders timestamps in UTC, with httpfs for a URL.

    The time zone is load-bearing, not hygiene: DuckDB renders a TIMESTAMP
    statistic as a string in the session zone, and this writes that string
    into the index as the instant a client prunes by. Left at a local zone
    every row group's time bounds would be silently shifted.
    """
    con = duckdb.connect()
    con.execute("SET TimeZone='UTC'")
    if is_url(location):
        con.execute("INSTALL httpfs; LOAD httpfs;")
    return con


# ---------------------------------------------------------------------------
# The schema: DuckDB's parquet_schema rows -> thrift SchemaElements
# ---------------------------------------------------------------------------

_LOGICAL_NULLARY = {
    "StringType": "STRING", "MapType": "MAP", "ListType": "LIST",
    "EnumType": "ENUM", "DateType": "DATE", "NullType": "NULL",
    "JsonType": "JSON", "BsonType": "BSON", "UUIDType": "UUID",
    "Float16Type": "FLOAT16", "FileType": "FILE",
}
_UNITS = (("MILLIS", "MilliSeconds"), ("MICROS", "MicroSeconds"),
          ("NANOS", "NanoSeconds"))
#: How DuckDB renders a thrift field the file does not set.
_DUCKDB_NULL = "<null>"


def _bool(text: str) -> bool:
    """DuckDB renders a thrift bool as 0/1; a later version may use words."""
    value = text.strip().lower()
    if value in ("1", "true"):
        return True
    if value in ("0", "false"):
        return False
    raise IndexError_(f"cannot read {text!r} as a boolean")


def _thrift_i8(text: str) -> int:
    """A thrift `i8` field as DuckDB renders it.

    Which is as the **raw byte**, not as a decimal: `IntType(bitWidth=8)`
    comes back with a literal `\\x08` in it, and bitWidth 32 with a literal
    space. Reading that as a number is the difference between
    `{bitWidth: 32}` and a refusal, and between a correct index and none at
    all for any file carrying an `INTEGER` logical type -- which the
    month-aligned writer produces and the backfill's own parts do.

    Both spellings are accepted because a later DuckDB may well print the
    number, and the two cannot collide: a decimal rendering is all digits,
    and a raw byte for any bit width parquet allows (8, 16, 32, 64) is a
    single character that is not a digit.
    """
    value = text.strip()
    if value.isdigit():
        return int(value)
    if len(text) == 1:
        return ord(text)
    raise IndexError_(f"cannot read {text!r} as a thrift i8")


def _time_unit(rendered: str) -> str:
    """`MICROS` out of `unit=TimeUnit(MILLIS=<null>, MICROS=MicroSeconds(), ...)`."""
    for name, marker in _UNITS:
        if re.search(rf"\b{name}={marker}\(\)", rendered):
            return name
    raise IndexError_(f"no time unit in {rendered!r}")


def logical_type(rendered: str | None) -> dict | None:
    """One DuckDB `parquet_schema.logical_type` rendering as thrift.

    The shapes are hyparquet's, because the reference reader hands this list
    straight to hyparquet as the file's schema: `{type: 'TIMESTAMP',
    isAdjustedToUTC, unit}` rather than the nested `TimeUnit` union thrift
    carries, and a GEOMETRY's `crs` as the raw PROJJSON string.

    **Raises on a rendering it does not know.** A logical type this dropped
    would change how a client decodes the column -- GEOMETRY above all, which
    is what makes hyparquet decode WKB at all (section 2) -- so an
    unrecognised one has to stop the build rather than publish an index that
    reads the file differently from its own footer.
    """
    if rendered is None or rendered == "":
        return None
    text = rendered.strip()
    name, _, rest = text.partition("(")
    if not rest.endswith(")"):
        raise IndexError_(f"unreadable logical_type {rendered!r}")
    body = rest[:-1]
    if name in _LOGICAL_NULLARY:
        return {"type": _LOGICAL_NULLARY[name]}
    if name == "DecimalType":
        match = re.fullmatch(r"scale=(-?\d+),\s*precision=(-?\d+)", body)
        if not match:
            raise IndexError_(f"unreadable DecimalType {rendered!r}")
        return {"type": "DECIMAL", "scale": int(match.group(1)),
                "precision": int(match.group(2))}
    if name in ("TimestampType", "TimeType"):
        match = re.fullmatch(r"isAdjustedToUTC=([^,]+),\s*unit=(.+)", body, re.S)
        if not match:
            raise IndexError_(f"unreadable {name} {rendered!r}")
        return {"type": "TIMESTAMP" if name == "TimestampType" else "TIME",
                "isAdjustedToUTC": _bool(match.group(1)),
                "unit": _time_unit(match.group(2))}
    if name == "IntType":
        match = re.fullmatch(r"bitWidth=(.+?),\s*isSigned=([^,]+)", body, re.S)
        if not match:
            raise IndexError_(f"unreadable IntType {rendered!r}")
        return {"type": "INTEGER", "bitWidth": _thrift_i8(match.group(1)),
                "isSigned": _bool(match.group(2))}
    if name == "VariantType":
        match = re.fullmatch(r"specification_version=(.+)", body, re.S)
        if not match:
            raise IndexError_(f"unreadable VariantType {rendered!r}")
        return {"type": "VARIANT",
                "specification_version": _thrift_i8(match.group(1))}
    if name in ("GeometryType", "GeographyType"):
        # `crs` is raw PROJJSON: it holds commas, parentheses and `=`, so it
        # is taken as everything to the right of `crs=` and never split on.
        # `<null>` is how DuckDB renders a field the file does not set, and
        # it has to come out as an absent key rather than as a CRS literally
        # named "<null>" -- a GeoParquet file that declares no CRS means
        # CRS84 by default, and saying otherwise would be a lie about the
        # coordinates.
        out: dict = {"type": "GEOMETRY" if name == "GeometryType" else "GEOGRAPHY"}
        if body:
            crs = body
            if name == "GeographyType" and ", algorithm=" in body:
                crs, _, algorithm = body.rpartition(", algorithm=")
                if algorithm != _DUCKDB_NULL:
                    out["algorithm"] = algorithm
            if not crs.startswith("crs="):
                raise IndexError_(f"unreadable {name} {rendered!r}")
            value = crs[len("crs="):]
            if value != _DUCKDB_NULL:
                out["crs"] = value
        return out
    raise IndexError_(
        f"unrecognised logical_type {rendered!r}. Refusing to write an index "
        f"that would drop it: a client reads this list as the file's schema, "
        f"and a dropped logical type changes how the column decodes.")


def _schema_element(row: dict) -> dict:
    """One thrift SchemaElement, with absent fields absent rather than null."""
    element: dict = {}
    for key in ("type", "repetition_type", "name"):
        if row.get(key) is not None:
            element[key] = row[key]
    if row.get("type_length") is not None:
        element["type_length"] = int(row["type_length"])
    if row.get("num_children") is not None:
        element["num_children"] = int(row["num_children"])
    if row.get("converted_type") is not None:
        element["converted_type"] = row["converted_type"]
    for key in ("scale", "precision", "field_id"):
        if row.get(key) is not None:
            element[key] = int(row[key])
    parsed = logical_type(row.get("logical_type"))
    if parsed is not None:
        element["logical_type"] = parsed
    return element


def _subtree_length(elements: list[dict], at: int) -> int:
    """Slots the depth-first subtree rooted at `elements[at]` occupies."""
    need, seen = 1, 0
    while need > 0:
        if at + seen >= len(elements):
            raise IndexError_("the schema ends inside a subtree")
        need -= 1
        need += elements[at + seen].get("num_children") or 0
        seen += 1
    return seen


def _leaf_entries(elements: list[dict], at: int,
                  prefix: list[str]) -> list[tuple[str, dict]]:
    """Every leaf under `elements[at]`, as (dotted path, schema element)."""
    path = [*prefix, elements[at]["name"]]
    children = elements[at].get("num_children") or 0
    if not children:
        return [(".".join(path), elements[at])]
    leaves: list[tuple[str, dict]] = []
    index = at + 1
    for _ in range(children):
        leaves.extend(_leaf_entries(elements, index, path))
        index += _subtree_length(elements, index)
    return leaves


def top_level_subtrees(elements: list[dict]) -> list[dict]:
    """One record per top-level column, in file order.

    `{name, start, length, leaves, elements}`: where its subtree begins in
    the schema list, how many slots it takes, the dotted path of each of its
    leaves, and each leaf's own schema element (which is what supplies the
    physical type, and the logical type a statistic is read against).
    """
    root = elements[0]
    out = []
    index = 1
    for _ in range(root.get("num_children") or 0):
        length = _subtree_length(elements, index)
        entries = _leaf_entries(elements, index, [])
        out.append({"name": elements[index]["name"], "start": index,
                    "length": length,
                    "leaves": [path for path, _ in entries],
                    "elements": dict(entries)})
        index += length
    return out


# ---------------------------------------------------------------------------
# Statistics: DuckDB's rendered VARCHAR -> what a footer parse would produce
# ---------------------------------------------------------------------------

def canonical_number(value):
    """A float that is a whole number, written the way JSON's one number type
    is normally written.

    JSON has a single number type, so `100` and `100.0` are the same value --
    but Python writes the second and JavaScript the first, and the reference
    reader of this format is JavaScript. Keeping to its spelling costs
    nothing semantically and is measurable: `eo:cloud_cover`'s bounds are
    0 and 100 in almost every one of the 2025 part's 825 row groups, and
    writing them `0.0`/`100.0` added 3,300 bytes. Doing this also makes a
    document byte-comparable against the reference generator's, which is
    how this implementation is checked.
    """
    if isinstance(value, float) and value.is_integer() and abs(value) < 2 ** 53:
        return int(value)
    return value


def _instant(rendered: str) -> str:
    """A DuckDB timestamp rendering as the ISO string a client compares.

    Section 2: an index has to carry what a footer parse *would have
    produced*, and the reference reader's footer parse yields a JavaScript
    `Date`, whose ISO form always has exactly three fractional digits and
    truncates anything finer. So `2025-01-05 22:28:49.98+00` becomes
    `2025-01-05T22:28:49.980Z`, and a microsecond tail is dropped rather than
    rounded -- which is the safe direction for a `min`, and for a `max` is
    what the other side already does.
    """
    text = rendered.strip().replace(" ", "T")
    if text.endswith("+00"):
        text = text[:-3] + "+00:00"
    elif text.endswith("Z"):
        text = text[:-1] + "+00:00"
    when = datetime.fromisoformat(text)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    when = when.astimezone(timezone.utc)
    return (when.strftime("%Y-%m-%dT%H:%M:%S")
            + f".{when.microsecond // 1000:03d}Z")


def _date(rendered: str) -> str:
    """A DATE statistic as the same ISO instant a `Date` would render."""
    return datetime.fromisoformat(rendered.strip()).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")


def statistic(rendered, element: dict):
    """One rendered statistic as the JSON value section 6.6.1 asks for.

    Returns `None` for a statistic the file does not carry. Raises for a
    column whose statistics have no form JSON can carry faithfully -- raw
    `BYTE_ARRAY` bounds, say, which a footer parse hands back as bytes and
    DuckDB renders lossily. The caller turns that into "this column carries
    no statistics", which is a correct index (a missing statistic costs a
    client bytes read, never rows), unless the column was named explicitly.
    """
    if rendered is None:
        return None
    physical = element.get("type")
    converted = element.get("converted_type")
    logical = (element.get("logical_type") or {}).get("type")
    if physical == "BOOLEAN":
        return _bool(str(rendered))
    if physical in _FLOAT_TYPES:
        return canonical_number(float(rendered))
    if physical in _INT_TYPES:
        if converted in _TIMESTAMP_CONVERTED or logical == "TIMESTAMP":
            return _instant(str(rendered))
        if converted == "DATE" or logical == "DATE":
            return _date(str(rendered))
        if converted == "DECIMAL" or logical == "DECIMAL":
            return canonical_number(float(rendered))
        if converted in ("TIME_MILLIS", "TIME_MICROS") or logical == "TIME":
            raise IndexError_(
                "a TIME column's statistics have no agreed JSON form here")
        return int(rendered)
    if physical == "BYTE_ARRAY" and (
            converted in _STRING_CONVERTED or logical in ("STRING", "ENUM", "JSON")):
        return str(rendered)
    raise IndexError_(
        f"statistics for a {physical} column with converted_type "
        f"{converted!r} / logical type {logical!r} have no faithful JSON form")


# ---------------------------------------------------------------------------
# Building the document
# ---------------------------------------------------------------------------

def _scalar_if_constant(values: list):
    """Section 6.6's collapse: one value in place of N identical ones."""
    return values[0] if values and all(v == values[0] for v in values) else values


def _default_stats(subtrees: list[dict], elements: list[dict],
                   covered: set[str]) -> list[str]:
    """Every covered scalar column whose own type is numeric or temporal.

    Long strings are left out: measured on the 2025 part, `links` and
    `thumbnail_url` cost 297 KB and 251 KB of what is otherwise a 0.4 MB
    document, and nothing filters by either. The tile column IS a string and
    IS worth its bytes, which is why the published sets name their columns
    explicitly (s2_collections.index_stats) instead of relying on this.
    """
    out = []
    for subtree in subtrees:
        if subtree["name"] not in covered:
            continue
        if subtree["leaves"] != [subtree["name"]]:
            continue
        element = elements[subtree["start"]]
        physical = element.get("type")
        logical = (element.get("logical_type") or {}).get("type")
        if physical == "BOOLEAN" or physical in _FLOAT_TYPES:
            out.append(subtree["name"])
        elif physical in _INT_TYPES and logical != "GEOMETRY":
            out.append(subtree["name"])
    return out


def build_index(con: duckdb.DuckDBPyConnection, location: str, href: str,
                facts: dict, columns: list[str] | None = None,
                stats: list[str] | None = None,
                geometry_column: str | None = None,
                generated: str | None = None) -> dict | None:
    """A `cng-pqidx/1.0` document for `location`, or None for no row groups.

    `href` is what goes into `file.href`: a sibling file name for a published
    part, so the document can be read from anywhere the part is. Offsets are
    absolute into the file either way (section 6.8 rule 2).
    """
    schema_rows = con.execute(
        "SELECT column_id, name, type, type_length, repetition_type, "
        "num_children, converted_type, scale, precision, field_id, "
        "logical_type FROM parquet_schema(?) ORDER BY column_id",
        [location]).fetchall()
    keys = ("column_id", "name", "type", "type_length", "repetition_type",
            "num_children", "converted_type", "scale", "precision",
            "field_id", "logical_type")
    elements = [_schema_element(dict(zip(keys, row))) for row in schema_rows]
    if not elements:
        raise IndexError_(f"{location}: no Parquet schema")

    subtrees = top_level_subtrees(elements)
    file_columns = [s["name"] for s in subtrees]
    keep_names = list(columns) if columns is not None else list(file_columns)
    missing = [name for name in keep_names if name not in file_columns]
    if missing:
        raise IndexError_(
            f"{location}: requested column(s) not in the footer's schema: "
            f"{', '.join(missing)}")
    covered = set(keep_names)
    # File order, per section 6.4: the pruned schema is the real one with
    # whole subtrees removed, not a reordering of it.
    kept = [s for s in subtrees if s["name"] in covered]

    # Leaf ordinal -> dotted path. parquet_metadata's `column_id` is the leaf
    # ordinal within the row group, and the row group's chunks are in
    # depth-first leaf order, which is what this list is. Matching on that
    # rather than on `path_in_schema` is deliberate: DuckDB renders the path
    # as a comma-joined string, which a column name containing ", " would
    # make ambiguous.
    leaf_paths: list[str] = []
    for subtree in subtrees:
        leaf_paths.extend(subtree["leaves"])

    rows = con.execute(
        "SELECT row_group_id, column_id, row_group_num_rows, num_values, "
        "compression, encodings, dictionary_page_offset, data_page_offset, "
        "total_compressed_size, total_uncompressed_size, stats_min_value, "
        "stats_max_value, stats_min, stats_max, stats_null_count, geo_bbox "
        "FROM parquet_metadata(?) ORDER BY row_group_id, column_id",
        [location]).fetchall()
    if not rows:
        return None

    num_row_groups = max(row[0] for row in rows) + 1
    group_rows = [0] * num_row_groups
    #: (row group, leaf path) -> that chunk's metadata row
    chunks: dict[tuple[int, str], tuple] = {}
    for row in rows:
        group, leaf_id = row[0], row[1]
        if leaf_id >= len(leaf_paths):
            raise IndexError_(
                f"{location}: row group {group} has a column {leaf_id} the "
                f"schema's {len(leaf_paths)} leaves cannot name")
        group_rows[group] = int(row[2])
        chunks[(group, leaf_paths[leaf_id])] = row
    if not all(group_rows):
        raise IndexError_(f"{location}: a row group reports zero rows")

    stats_names = (list(stats) if stats is not None
                   else _default_stats(subtrees, elements, covered))
    stats_explicit = stats is not None
    unknown_stats = [name for name in stats_names if name not in covered]
    if unknown_stats:
        raise IndexError_(
            f"{location}: --stats names column(s) that are not covered: "
            f"{', '.join(unknown_stats)}")

    out_columns: list[dict] = []
    stats_carried: list[str] = []
    warnings: list[str] = []
    for subtree in kept:
        scalar = subtree["leaves"] == [subtree["name"]]
        want_stats = scalar and subtree["name"] in stats_names
        for leaf in subtree["leaves"]:
            element = subtree["elements"][leaf]
            first = chunks.get((0, leaf))
            if first is None:
                raise IndexError_(
                    f"{location}: leaf {leaf!r} has no column chunk in row group 0")
            entry: dict = {
                "path": leaf,
                "type": element.get("type"),
                "codec": first[4],
                "encodings": [e.strip() for e in (first[5] or "").split(",") if e.strip()],
                "offset": [],
                "length": [],
                "num_values": [],
                # Always carried, never optional. Section 6.6 has it as
                # RECOMMENDED and says a client must degrade without it; the
                # reader as built reads a missing one as zero instead, which
                # silently skews every output-size estimate. It costs about
                # 6 KB a column on an 825-group part. There is no mode that
                # leaves it out.
                "uncompressed": [],
            }
            dict_pages: list[int] = []
            minimums: list = []
            maximums: list = []
            null_counts: list = []
            stats_failed: str | None = None
            for group in range(num_row_groups):
                chunk = chunks.get((group, leaf))
                if chunk is None:
                    raise IndexError_(
                        f"{location}: leaf {leaf!r} has no column chunk in "
                        f"row group {group}")
                dictionary, data = chunk[6], chunk[7]
                entry["offset"].append(int(dictionary if dictionary is not None else data))
                entry["length"].append(int(chunk[8]))
                entry["num_values"].append(int(chunk[3]))
                entry["uncompressed"].append(int(chunk[9]))
                dict_pages.append(1 if dictionary is not None else 0)
                if want_stats and stats_failed is None:
                    try:
                        minimums.append(statistic(
                            chunk[10] if chunk[10] is not None else chunk[12], element))
                        maximums.append(statistic(
                            chunk[11] if chunk[11] is not None else chunk[13], element))
                    except IndexError_ as exc:
                        stats_failed = str(exc)
                    null_counts.append(None if chunk[14] is None else int(chunk[14]))
            if stats_failed is not None:
                if stats_explicit:
                    raise IndexError_(
                        f"{location}: --stats names {subtree['name']!r}, but "
                        f"{stats_failed}")
                warnings.append(
                    f"{subtree['name']}: no statistics carried ({stats_failed})")
                minimums, maximums, null_counts = [], [], []
            entry["num_values"] = _scalar_if_constant(entry["num_values"])
            if any(dict_pages):
                entry["dict"] = dict_pages
            if minimums and not all(v is None for v in minimums):
                entry["min"] = minimums
            if maximums and not all(v is None for v in maximums):
                entry["max"] = maximums
            if null_counts and not all(v is None for v in null_counts):
                entry["null_count"] = _scalar_if_constant(null_counts)
            if ("min" in entry or "max" in entry) and subtree["name"] not in stats_carried:
                stats_carried.append(subtree["name"])
            out_columns.append(entry)

    # The geometry column: explicit, else the one covered scalar column whose
    # chunks carry native GeospatialStatistics.
    if geometry_column is None:
        for subtree in kept:
            if subtree["leaves"] != [subtree["name"]]:
                continue
            if any(chunks.get((g, subtree["name"]), (None,) * 16)[15]
                   for g in range(num_row_groups)):
                geometry_column = subtree["name"]
                break
    if geometry_column is not None and geometry_column not in covered:
        raise IndexError_(
            f"{location}: --geometry names {geometry_column!r}, which is not covered")

    pruned_schema = [{**elements[0], "num_children": len(kept)}]
    for subtree in kept:
        pruned_schema.extend(
            elements[subtree["start"]:subtree["start"] + subtree["length"]])

    index: dict = {
        "spec": INDEX_SPEC,
        "generated": generated or datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"),
        "generator": GENERATOR,
        "file": {
            "href": href,
            "byte_length": facts["byte_length"],
            **({"footer_length": facts["footer_length"]}
               if facts.get("footer_length") is not None else {}),
            **({"last_modified": facts["last_modified"]}
               if facts.get("last_modified") else {}),
        },
        "num_rows": sum(group_rows),
        "coverage": {
            "columns": keep_names,
            "complete": len(keep_names) == len(file_columns),
            "file_columns": file_columns,
            "statistics": stats_carried,
            **({"geometry_statistics": [geometry_column]}
               if geometry_column else {}),
        },
        "schema": pruned_schema,
        "row_groups": {"num_rows": group_rows},
        "columns": out_columns,
    }
    if geometry_column:
        boxes = []
        for group in range(num_row_groups):
            chunk = chunks.get((group, geometry_column))
            box = chunk[15] if chunk else None
            boxes.append(
                [canonical_number(box[k])
                 for k in ("xmin", "ymin", "xmax", "ymax")]
                if box and box.get("xmin") is not None else None)
        index["geometry"] = {"column": geometry_column, "bbox": boxes}

    validate(index)
    index["_warnings"] = warnings
    return index


def validate(index: dict) -> None:
    """Section 11's structural checks, on a document about to be written.

    Not the round trip against a second parser -- there is only one parser
    here, and a document that disagreed with it would disagree with itself.
    What this catches is the class of mistake that makes a document
    unreadable rather than wrong: a pruned schema whose `num_children`
    counts do not add up, an array that is not parallel to the row groups, a
    covered struct missing one of its leaves, a `columns[]` that is not in
    the schema's leaf order, a byte range that is not an integer, a row count
    that is not the sum of its groups. `--check` re-reads the footer
    and compares every offset back; the reference generator's `--check`
    rebuilds hyparquet metadata from the document and compares the read
    ranges it plans. Both are stronger, and both need the real file.
    """
    elements = index["schema"]
    subtrees = top_level_subtrees(elements)
    consumed = 1 + sum(s["length"] for s in subtrees)
    if consumed != len(elements):
        raise IndexError_(
            f"the pruned schema has {len(elements)} element(s) but its "
            f"num_children counts describe {consumed}")
    names = {s["name"] for s in subtrees}
    if names != set(index["coverage"]["columns"]):
        raise IndexError_(
            "coverage.columns and the pruned schema's top-level columns differ")
    groups = len(index["row_groups"]["num_rows"])
    if sum(index["row_groups"]["num_rows"]) != index["num_rows"]:
        raise IndexError_("num_rows is not the sum of row_groups.num_rows")
    # columns[] is in the pruned schema's own depth-first leaf order, and
    # that is a contract rather than a tidiness: hyparquet addresses a row
    # group's column chunks positionally, so a document whose columns[] ran
    # in some other order -- the order `--columns` was typed in, say -- would
    # plan reads against the wrong chunks. The draft does not state it yet
    # (the reader does not check it yet either), so this is the end that
    # enforces it.
    expected = [leaf for subtree in subtrees for leaf in subtree["leaves"]]
    got = [column["path"] for column in index["columns"]]
    if got != expected:
        missing = [leaf for leaf in expected if leaf not in set(got)]
        if missing:
            raise IndexError_(
                f"covered column leaf/leaves {', '.join(missing)} have no "
                f"entry in columns[] (half-covered struct)")
        raise IndexError_(
            "columns[] is not in the pruned schema's depth-first leaf order: "
            f"expected {expected}, got {got}")
    for column in index["columns"]:
        for field in ("offset", "length", "uncompressed"):
            value = column.get(field)
            if not isinstance(value, list) or len(value) != groups:
                raise IndexError_(
                    f"columns[] entry {column['path']!r}: {field} must be an "
                    f"array of {groups} entries")
            if not all(isinstance(v, int) and not isinstance(v, bool)
                       for v in value):
                raise IndexError_(
                    f"columns[] entry {column['path']!r}: every {field} entry "
                    f"must be a JSON integer, never null or a string")
        for field in ("dict", "min", "max"):
            value = column.get(field)
            if value is not None and len(value) != groups:
                raise IndexError_(
                    f"columns[] entry {column['path']!r}: {field} has "
                    f"{len(value)} entries, not {groups}")
        for field in ("num_values", "null_count"):
            value = column.get(field)
            if isinstance(value, list) and len(value) != groups:
                raise IndexError_(
                    f"columns[] entry {column['path']!r}: {field} has "
                    f"{len(value)} entries, not {groups}")
        values = column.get("num_values")
        if values is None:
            raise IndexError_(
                f"columns[] entry {column['path']!r}: num_values is required")
        for value in (values if isinstance(values, list) else [values]):
            if not isinstance(value, int) or isinstance(value, bool):
                raise IndexError_(
                    f"columns[] entry {column['path']!r}: num_values must be "
                    f"a JSON integer, or an array of them")
    geometry = index.get("geometry")
    if geometry is not None and len(geometry["bbox"]) != groups:
        raise IndexError_(
            f"geometry.bbox has {len(geometry['bbox'])} entries, not {groups}")


def serialise(index: dict, indent: bool = False) -> str:
    """The document as the bytes that get published.

    `separators` is not cosmetic. This format's whole claim is that it is
    small *uncompressed*, because data.source.coop serves JSON with
    `no-transform` and nothing on the wire is gzipped. Python's default
    `", "` and `": "` separators cost 54,764 bytes -- 13% -- on the 2025
    part's index, for whitespace no reader looks at. `--indent` is for
    reading one by eye and says so.
    """
    if indent:
        return json.dumps(index, indent=2)
    return json.dumps(index, separators=(",", ":"))


def size_warnings(index: dict, raw_length: int) -> list[str]:
    """What is worth saying about a document that is still valid."""
    out = []
    if not index.get("geometry"):
        out.append("no geometry bbox: every area query against this file will "
                   "be a full scan")
    footer = index["file"].get("footer_length")
    if footer and raw_length > footer * SIZE_WARN_FRACTION:
        out.append(
            f"the index is {raw_length:,} bytes, more than "
            f"{SIZE_WARN_FRACTION:.0%} of the {footer:,}-byte footer it "
            f"replaces -- the column list may be wide enough that the footer "
            f"is the better deal")
    return out


# ---------------------------------------------------------------------------
# The pipeline's entry point
# ---------------------------------------------------------------------------

def index_path_for(part: Path) -> Path:
    """`<stem>.pqidx.json` beside a part."""
    return part.with_name(part.name[:-len(".parquet")] + INDEX_SUFFIX)


_YEAR_DIR = re.compile(r"^year=\d{4}$")


def published_href(part: Path, config: CollectionConfig) -> str:
    """What `file.href` says: the part's absolute published HTTPS URL.

    Section 6.2 allows a relative href, and a sibling file name would be
    shorter -- but a client that has the part's URL will compare this against
    it, and an absolute URL is the form that still means something when the
    index is read from somewhere else (the format allows exactly that, since
    every offset in it is absolute into the file). A staged part lives at
    `<staging>/<collection>/year=YYYY/<name>`, which is the published layout,
    so the published URL is the parent directory plus the file name. A part
    staged somewhere that is not a year directory has no published URL to
    state, and falls back to its own name.
    """
    if _YEAR_DIR.match(part.parent.name):
        return f"{config.public_base}/{part.parent.name}/{part.name}"
    return part.name


def write_index_for_part(part: Path,
                         config: CollectionConfig | None = None,
                         con: duckdb.DuckDBPyConnection | None = None,
                         href: str | None = None,
                         quiet: bool = False) -> Path | None:
    """Index one just-written local part. Returns the path, or None.

    This is what `s2_build.py` calls the moment a part has passed its gpio
    check, so an index is never older than the bytes it describes. Any index
    already at that name is removed first: a part that is rewritten and whose
    index then fails to generate must not leave the previous one behind for
    the upload to publish over the new bytes.

    None means the part has no row groups -- a zero-row live part -- and
    there is nothing to index.
    """
    config = config or cols.get(cols.DEFAULT)
    destination = index_path_for(part)
    destination.unlink(missing_ok=True)
    own = con is None
    con = con or connect(str(part))
    try:
        # Row groups before columns, deliberately. A zero-row part gets no
        # index whatever is asked of it, and asking first means a caller
        # that passed the wrong collection's column list for an empty file
        # -- which is every `write_empty_part` call that does not name one
        # -- gets None rather than "no such column".
        groups = con.execute(
            "SELECT num_row_groups FROM parquet_file_metadata(?)",
            [str(part)]).fetchone()[0]
        if not groups:
            if not quiet:
                print(f"  {part.name}: no row groups, so no index", flush=True)
            return None
        index = build_index(
            con, str(part), href or published_href(part, config),
            source_facts(str(part)),
            columns=list(config.index_columns), stats=list(config.index_stats))
    finally:
        if own:
            con.close()
    if index is None:
        if not quiet:
            print(f"  {part.name}: no row groups, so no index", flush=True)
        return None
    warnings = index.pop("_warnings", [])
    body = serialise(index)
    destination.write_text(body)
    for warning in warnings + size_warnings(index, len(body)):
        print(f"  {destination.name}: {warning}", file=sys.stderr, flush=True)
    if not quiet:
        print(f"  {destination.name}: {len(body):,} bytes, "
              f"{len(index['row_groups']['num_rows'])} row group(s), "
              f"{len(index['coverage']['columns'])} of "
              f"{len(index['coverage']['file_columns'])} column(s)", flush=True)
    return destination


# ---------------------------------------------------------------------------
# --check
# ---------------------------------------------------------------------------

def check(con: duckdb.DuckDBPyConnection, location: str, index_path: Path) -> None:
    """Validate a written index against the real footer. Raises on failure.

    Three things, in the order they can be wrong. The envelope and the
    structure, by `validate()`. The binding, because an index whose
    `byte_length` or `Last-Modified` no longer matches the file is the one
    failure mode that makes a client read at the wrong offsets. And then
    every offset, length, row count and statistic, re-derived from the footer
    and compared -- which is what turns "the index was written from this
    file" into "the index still describes this file".
    """
    document = json.loads(index_path.read_text())
    if document.get("spec") != INDEX_SPEC:
        raise IndexError_(
            f"{index_path}: spec is {document.get('spec')!r}, not {INDEX_SPEC!r}")
    validate(document)
    facts = source_facts(location)
    if document["file"]["byte_length"] != facts["byte_length"]:
        raise IndexError_(
            f"{index_path}: file.byte_length is "
            f"{document['file']['byte_length']:,} but {location} is "
            f"{facts['byte_length']:,} bytes")
    recorded = document["file"].get("last_modified")
    if recorded and facts["last_modified"] and recorded != facts["last_modified"]:
        raise IndexError_(
            f"{index_path}: file.last_modified is {recorded!r} but the source "
            f"now reports {facts['last_modified']!r}")
    fresh = build_index(
        con, location, document["file"]["href"], facts,
        columns=list(document["coverage"]["columns"]),
        stats=list(document["coverage"]["statistics"]),
        geometry_column=(document["coverage"].get("geometry_statistics") or [None])[0],
        generated=document.get("generated"))
    if fresh is None:
        raise IndexError_(f"{location} has no row groups, but {index_path} describes it")
    fresh.pop("_warnings", None)
    for field in ("num_rows", "row_groups", "schema"):
        if fresh[field] != document[field]:
            raise IndexError_(f"{index_path}: {field} disagrees with the footer")
    want = {c["path"]: c for c in fresh["columns"]}
    got = {c["path"]: c for c in document["columns"]}
    if set(want) != set(got):
        raise IndexError_(
            f"{index_path}: columns[] covers {sorted(got)}, the footer gives "
            f"{sorted(want)}")
    for path, column in want.items():
        for field in ("type", "codec", "encodings", "offset", "length",
                      "num_values", "min", "max", "null_count", "dict",
                      "uncompressed"):
            if column.get(field) != got[path].get(field):
                raise IndexError_(
                    f"{index_path}: columns[{path!r}].{field} disagrees with "
                    f"the footer")
    if fresh.get("geometry") != document.get("geometry"):
        raise IndexError_(f"{index_path}: geometry disagrees with the footer")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    cols.add_collection_arg(ap)
    ap.add_argument("inputs", nargs="+", metavar="PART",
                    help="a local .parquet path or an https URL")
    ap.add_argument("--columns", help="comma list; overrides the collection's")
    ap.add_argument("--stats", help="comma list; overrides the collection's")
    ap.add_argument("--geometry", help="the column whose row-group bbox to carry")
    ap.add_argument("--out", help="output path; one input only")
    ap.add_argument("--indent", action="store_true",
                    help="pretty-print; for reading, never for publication")
    ap.add_argument("--check", metavar="PATH",
                    help="validate this index against the source's footer")
    a = ap.parse_args(argv)
    config = cols.get(a.collection)
    if (a.out or a.check) and len(a.inputs) != 1:
        ap.error("--out and --check take exactly one input")

    def split(value, fallback):
        if value is None:
            return list(fallback)
        return [name.strip() for name in value.split(",") if name.strip()]

    columns = split(a.columns, config.index_columns)
    stats = split(a.stats, config.index_stats)

    try:
        if a.check:
            location = a.inputs[0]
            con = connect(location)
            check(con, location, Path(a.check))
            print(f"{a.check} checks out against {location}")
            return 0
        for location in a.inputs:
            con = connect(location)
            facts = source_facts(location)
            # A URL input describes itself; a local part describes the object
            # it will be published as (published_href, which is what the
            # pipeline writes).
            href = (location if is_url(location)
                    else published_href(Path(location), config))
            index = build_index(con, location, href, facts, columns=columns,
                                stats=stats, geometry_column=a.geometry)
            if index is None:
                print(f"{location}: no row groups, so no index")
                continue
            warnings = index.pop("_warnings", [])
            body = serialise(index, indent=a.indent)
            if a.out:
                destination = Path(a.out)
            elif is_url(location):
                destination = Path.cwd() / (href[:-len(".parquet")] + INDEX_SUFFIX)
            else:
                destination = index_path_for(Path(location))
            destination.write_text(body)
            for warning in warnings + size_warnings(index, len(body)):
                print(f"[warn] {destination}: {warning}", file=sys.stderr)
            print(f"{location} -> {destination}")
            print(f"  {len(body):,} bytes raw, covering "
                  f"{len(index['coverage']['columns'])}/"
                  f"{len(index['coverage']['file_columns'])} column(s), "
                  f"{len(index['row_groups']['num_rows'])} row group(s), "
                  f"{index['num_rows']:,} rows")
            if index["coverage"]["statistics"]:
                print("  statistics: "
                      + ", ".join(index["coverage"]["statistics"]))
            if index.get("geometry"):
                print(f"  geometry bbox: {index['geometry']['column']}")
    except (IndexError_, duckdb.Error, OSError, urllib.error.URLError) as exc:
        print(f"[fail] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
