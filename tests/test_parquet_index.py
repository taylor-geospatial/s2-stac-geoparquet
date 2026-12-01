"""A published footer index must describe the file it sits beside, exactly.

tools/make_parquet_index.py writes a `cng-pqidx/1.0` document: the slice of a
part's Parquet footer a client needs to plan a read of it. Every number in it
is an absolute byte offset into the part, so the failure mode this file
defends against is not a crash but a read at the wrong place -- which is why
the assertions below compare the document back against DuckDB's own view of
the footer rather than against a recorded expectation.

Four groups, in order of what they protect:

1. The round trip. Every offset, length, row count and statistic in the
   document equals what the footer says, and `check()` says so for a
   document that matches and refuses one that does not.
2. The shapes the reader depends on. `columns[]` in the schema's own
   depth-first leaf order (hyparquet addresses row-group chunks
   positionally), integers where integers are promised, `uncompressed`
   always carried, the GEOMETRY logical type verbatim.
3. What the pipeline does with it: an index beside every part it writes,
   none for a part with no row groups, and no stale one left behind.
4. The STAC binding make_items.py publishes, which is the only way a client
   finds an index without a request that 404s on every part that has none.

No network. One real Parquet file, written here by DuckDB.

Run: python3 -m pytest tests/test_parquet_index.py -q
"""
import json
import sys
from pathlib import Path

import duckdb
import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import s2_collections as cols  # noqa: E402
from make_items import (  # noqa: E402
    build_item, connect as item_connection, discover, index_name,
    recorded_index,
)
from make_parquet_index import (  # noqa: E402
    INDEX_SPEC, INDEX_SUFFIX, IndexError_, build_index, canonical_number,
    check, index_path_for, logical_type, published_href, serialise,
    source_facts, statistic, top_level_subtrees, validate,
    write_index_for_part,
)

C1 = cols.get("sentinel-2-c1-l2a")
FIRST = cols.get("sentinel-2-l2a")

# Enough of a part to exercise every shape the format has: a scalar string, a
# timestamp, a double, a LIST of doubles (`bbox`), a LIST of STRUCT (`links`,
# four leaves under one covered column), a dictionary-encoded string, and a
# geometry. Small row groups so there are several of them -- the parallel
# arrays are the thing most worth testing, and one row group would test none
# of it.
PART_SQL = """
SELECT
  'S2A_T01CCV_' || strftime(d, '%Y%m%d') || 'T000000_L2A'       AS id,
  d::TIMESTAMPTZ                                                AS datetime,
  [0.5, 1.5, 2.5, 3.5]                                          AS bbox,
  [{'href': 'https://example.invalid/a', 'rel': 'self',
    'title': 'a', 'type': 'application/json'}]                  AS links,
  'https://example.invalid/thumb.jpg'                           AS thumbnail_url,
  'sentinel-2a'                                                 AS platform,
  'sentinel-2'                                                  AS constellation,
  (row_number() OVER ())::DOUBLE                                AS "eo:cloud_cover",
  0.0                                                           AS "s2:nodata_pixel_percentage",
  '05.11'                                                        AS "s2:processing_baseline",
  '01CCV'                                                        AS _tile,
  'extra'                                                        AS "s2:product_type",
  ST_Point(row_number() OVER () % 7, 1.0)                        AS geometry
FROM (SELECT unnest(generate_series(DATE '2026-01-01', DATE '2026-02-09',
                                    INTERVAL 1 DAY)) AS d)
"""


@pytest.fixture(scope="module")
def con():
    connection = duckdb.connect()
    connection.execute("SET TimeZone='UTC'")
    connection.execute("INSTALL spatial; LOAD spatial;")
    return connection


@pytest.fixture(scope="module")
def part(tmp_path_factory, con) -> Path:
    """One real part, in a `year=` directory as the pipeline stages it."""
    path = tmp_path_factory.mktemp("stage") / "year=2026" / "items.parquet"
    path.parent.mkdir(parents=True)
    con.execute(f"COPY ({PART_SQL}) TO '{path}' "
                f"(FORMAT PARQUET, COMPRESSION zstd, ROW_GROUP_SIZE 9, "
                f"GEOPARQUET_VERSION 'V2')")
    return path


@pytest.fixture(scope="module")
def index(con, part) -> dict:
    built = build_index(con, str(part), published_href(part, C1),
                        source_facts(str(part)),
                        columns=list(C1.index_columns),
                        stats=list(C1.index_stats))
    built.pop("_warnings", None)
    return built


def footer_rows(con, part: Path) -> dict:
    """(row group, dotted leaf path) -> the footer's numbers for that chunk.

    DuckDB renders `path_in_schema` comma-joined, so it is turned back into
    the dotted form the index uses. Safe here because no column in this
    catalog has a comma in its name; the generator itself matches on the leaf
    ordinal instead, precisely so that it does not have to rely on that.
    """
    rows = con.execute(
        "SELECT row_group_id, replace(path_in_schema, ', ', '.'), num_values, "
        "dictionary_page_offset, data_page_offset, total_compressed_size, "
        f"total_uncompressed_size FROM parquet_metadata('{part}')").fetchall()
    return {(r[0], r[1]): r for r in rows}


def leaf_order(index: dict) -> list[str]:
    return [leaf for subtree in top_level_subtrees(index["schema"])
            for leaf in subtree["leaves"]]


# --- 1. the round trip -------------------------------------------------

def test_every_byte_range_equals_the_footers(con, part, index):
    """The check that makes a wrong offset impossible to publish."""
    footer = footer_rows(con, part)
    groups = len(index["row_groups"]["num_rows"])
    compared = 0
    for column in index["columns"]:
        assert column["path"] in leaf_order(index)
        for group in range(groups):
            real = footer[(group, column["path"])]
            start = real[3] if real[3] is not None else real[4]
            assert column["offset"][group] == start, column["path"]
            assert column["length"][group] == real[5], column["path"]
            assert column["uncompressed"][group] == real[6], column["path"]
            values = column["num_values"]
            assert (values[group] if isinstance(values, list) else values) \
                == real[2], column["path"]
            compared += 1
    assert compared == groups * len(index["columns"])


def test_row_counts_sum_to_the_files(con, part, index):
    total = con.execute(
        f"SELECT num_rows FROM parquet_file_metadata('{part}')").fetchone()[0]
    assert index["num_rows"] == total
    assert sum(index["row_groups"]["num_rows"]) == total
    assert len(index["row_groups"]["num_rows"]) == con.execute(
        f"SELECT num_row_groups FROM parquet_file_metadata('{part}')"
    ).fetchone()[0]


def test_statistics_equal_the_footers(con, part, index):
    """A statistic is what a client prunes by, so a wrong one loses rows."""
    carried = {c["path"]: c for c in index["columns"] if "min" in c}
    assert set(carried) == {"datetime", "eo:cloud_cover", "_tile"}
    for path, column in carried.items():
        real = con.execute(
            "SELECT row_group_id, stats_min_value, stats_max_value, "
            f"stats_null_count FROM parquet_metadata('{part}') "
            "WHERE path_in_schema = ? ORDER BY row_group_id", [path]).fetchall()
        assert len(real) == len(column["min"])
        element = next(e for e in index["schema"] if e.get("name") == path)
        for group, low, high, nulls in real:
            assert column["min"][group] == statistic(low, element), path
            assert column["max"][group] == statistic(high, element), path
            counts = column.get("null_count")
            if counts is not None:
                got = counts[group] if isinstance(counts, list) else counts
                assert got == nulls, path


def test_check_passes_its_own_output(con, part, index, tmp_path):
    written = tmp_path / "items.pqidx.json"
    written.write_text(serialise(index))
    check(con, str(part), written)  # raises on any disagreement


def test_check_refuses_a_stale_byte_length(con, part, index, tmp_path):
    stale = json.loads(serialise(index))
    stale["file"]["byte_length"] += 1
    path = tmp_path / "stale.pqidx.json"
    path.write_text(json.dumps(stale))
    with pytest.raises(IndexError_, match="byte_length"):
        check(con, str(part), path)


def test_check_refuses_a_moved_offset(con, part, index, tmp_path):
    """The one failure a client cannot detect for itself, so --check must."""
    moved = json.loads(serialise(index))
    moved["columns"][0]["offset"][0] += 8
    path = tmp_path / "moved.pqidx.json"
    path.write_text(json.dumps(moved))
    with pytest.raises(IndexError_, match="disagrees with the footer"):
        check(con, str(part), path)


def test_check_refuses_a_wrong_statistic(con, part, index, tmp_path):
    wrong = json.loads(serialise(index))
    column = next(c for c in wrong["columns"] if c["path"] == "eo:cloud_cover")
    column["max"][0] = 999
    path = tmp_path / "wrong.pqidx.json"
    path.write_text(json.dumps(wrong))
    with pytest.raises(IndexError_, match="disagrees with the footer"):
        check(con, str(part), path)


def test_check_refuses_a_document_of_the_wrong_spec(con, part, index, tmp_path):
    other = json.loads(serialise(index))
    other["spec"] = "cng-pqidx/2.0"
    path = tmp_path / "other.pqidx.json"
    path.write_text(json.dumps(other))
    with pytest.raises(IndexError_, match="spec"):
        check(con, str(part), path)


# --- 2. the shapes the reader depends on -------------------------------

def test_columns_are_in_schema_leaf_order(index):
    """hyparquet addresses a row group's chunks positionally.

    A `columns[]` in any other order -- the order `--columns` was typed in,
    say -- would plan reads against the wrong chunks. The draft does not
    state this yet, so this end is what enforces it.
    """
    assert [c["path"] for c in index["columns"]] == leaf_order(index)
    # And that order is the FILE's, not the order the columns were asked for.
    # `geometry` is asked for fourth and is the file's last column, so the
    # two orders really do differ and the test is not vacuous.
    assert index["coverage"]["columns"] == list(C1.index_columns)
    assert index["coverage"]["columns"].index("geometry") == 3
    assert index["columns"][-1]["path"] == "geometry"
    assert [s["name"] for s in top_level_subtrees(index["schema"])] \
        != index["coverage"]["columns"]


def test_a_covered_struct_carries_every_leaf(index):
    """`links` is a LIST of STRUCT: four leaves under one covered column."""
    leaves = [c["path"] for c in index["columns"]
              if c["path"].startswith("links.")]
    assert sorted(leaves) == [
        "links.list.element.href", "links.list.element.rel",
        "links.list.element.title", "links.list.element.type"]


def test_byte_fields_are_json_integers(index):
    groups = len(index["row_groups"]["num_rows"])
    for column in index["columns"]:
        for field in ("offset", "length", "uncompressed"):
            values = column[field]
            assert len(values) == groups
            assert all(isinstance(v, int) and not isinstance(v, bool)
                       for v in values), f"{column['path']}.{field}"


def test_uncompressed_is_always_carried(index):
    """A reader that reads a missing one as zero skews every size estimate,
    so there is no mode that leaves it out."""
    assert all("uncompressed" in c for c in index["columns"])


def test_the_geometry_logical_type_is_carried(index):
    """Dropping it stops a client decoding WKB at all.

    This fixture declares no CRS, which GeoParquet reads as CRS84. DuckDB
    renders that absence as `crs=<null>`, and the key has to come out absent
    rather than as a CRS literally named "<null>".
    """
    element = next(e for e in index["schema"] if e.get("name") == "geometry")
    assert element["logical_type"] == {"type": "GEOMETRY"}


def test_the_geometry_row_group_boxes_are_the_footers(con, part, index):
    """The one thing that prunes an area query on this dataset."""
    geometry = index["geometry"]
    assert geometry["column"] == "geometry"
    assert index["coverage"]["geometry_statistics"] == ["geometry"]
    real = con.execute(
        "SELECT row_group_id, geo_bbox FROM parquet_metadata("
        f"'{part}') WHERE path_in_schema = 'geometry' ORDER BY row_group_id"
    ).fetchall()
    assert len(real) == len(geometry["bbox"])
    assert any(box is not None for box in geometry["bbox"])
    for group, box in real:
        if box is None or box["xmin"] is None:
            assert geometry["bbox"][group] is None
            continue
        assert geometry["bbox"][group] == [
            box["xmin"], box["ymin"], box["xmax"], box["ymax"]]


def test_the_pruned_schema_is_the_covered_columns(index):
    top = [s["name"] for s in top_level_subtrees(index["schema"])]
    assert set(top) == set(C1.index_columns)
    assert index["schema"][0]["num_children"] == len(C1.index_columns)
    # A column the file has and the index does not cover is absent from the
    # schema and named in file_columns, which is how a client can still
    # answer "what does this file hold?" without the footer.
    assert "s2:product_type" not in top
    assert "s2:product_type" in index["coverage"]["file_columns"]
    assert index["coverage"]["complete"] is False


def test_an_unrecognised_logical_type_is_refused():
    """Refusing beats dropping: a dropped logical type changes the decode."""
    with pytest.raises(IndexError_, match="unrecognised logical_type"):
        logical_type("SomethingNewType(flavour=3)")


def test_logical_types_are_read_as_hyparquet_shapes():
    assert logical_type(None) is None
    assert logical_type("JsonType()") == {"type": "JSON"}
    assert logical_type("StringType()") == {"type": "STRING"}
    assert logical_type(
        "TimestampType(isAdjustedToUTC=1, unit=TimeUnit(MILLIS=<null>, "
        "MICROS=MicroSeconds(), NANOS=<null>))") == {
            "type": "TIMESTAMP", "isAdjustedToUTC": True, "unit": "MICROS"}
    assert logical_type(
        "TimestampType(isAdjustedToUTC=0, unit=TimeUnit(MILLIS=<null>, "
        "MICROS=<null>, NANOS=NanoSeconds()))") == {
            "type": "TIMESTAMP", "isAdjustedToUTC": False, "unit": "NANOS"}
    assert logical_type("DecimalType(scale=3, precision=10)") == {
        "type": "DECIMAL", "scale": 3, "precision": 10}
    assert logical_type("IntType(bitWidth=32, isSigned=0)") == {
        "type": "INTEGER", "bitWidth": 32, "isSigned": False}
    # The crs is raw PROJJSON: it holds commas, parens and `=`, and is taken
    # whole rather than split on.
    crs = '{"type":"GeographicCRS","a":{"b":1},"c":"x, y = z"}'
    assert logical_type(f"GeometryType(crs={crs})") == {
        "type": "GEOMETRY", "crs": crs}
    assert logical_type(f"GeographyType(crs={crs}, algorithm=SPHERICAL)") == {
        "type": "GEOGRAPHY", "crs": crs, "algorithm": "SPHERICAL"}


def test_a_timestamp_statistic_is_the_instant_a_footer_parse_would_give():
    """Three fractional digits, truncated, UTC -- what a `Date` renders.

    The reference reader's footer parse yields a JavaScript `Date`, and an
    index has to carry what that parse would have produced, not DuckDB's
    rendering of the same bytes.
    """
    element = {"type": "INT64", "converted_type": "TIMESTAMP_MICROS"}
    assert statistic("2025-01-05 22:28:49.98+00", element) \
        == "2025-01-05T22:28:49.980Z"
    assert statistic("2025-01-05 22:28:49+00", element) \
        == "2025-01-05T22:28:49.000Z"
    # Finer than a millisecond is truncated, never rounded up: a `max` that
    # rounded up would claim rows the group does not hold.
    assert statistic("2025-01-05 22:28:49.999999+00", element) \
        == "2025-01-05T22:28:49.999Z"
    assert statistic(None, element) is None


def test_a_statistic_with_no_faithful_json_form_is_refused():
    with pytest.raises(IndexError_):
        statistic("deadbeef", {"type": "BYTE_ARRAY"})
    with pytest.raises(IndexError_):
        statistic("1", {"type": "INT96"})


def test_whole_floats_are_written_the_way_json_writes_numbers():
    """JSON has one number type; `100.0` costs bytes and `100` does not."""
    assert canonical_number(100.0) == 100
    assert isinstance(canonical_number(100.0), int)
    assert canonical_number(0.5) == 0.5
    assert canonical_number(-0.0) == 0


def test_the_published_bytes_carry_no_whitespace(index):
    """The format's claim is that it is small UNCOMPRESSED: source.coop
    serves JSON with `no-transform`, so nothing on the wire is gzipped."""
    body = serialise(index)
    assert len(body) < len(json.dumps(index))   # Python's default separators
    assert json.loads(body) == index            # and nothing lost for it
    assert serialise(index, indent=True).startswith("{\n")


# --- validate() --------------------------------------------------------

def test_validate_refuses_a_short_parallel_array(index):
    broken = json.loads(serialise(index))
    broken["columns"][0]["offset"].pop()
    with pytest.raises(IndexError_, match="offset"):
        validate(broken)


def test_validate_refuses_a_reordered_columns_array(index):
    broken = json.loads(serialise(index))
    broken["columns"].reverse()
    with pytest.raises(IndexError_, match="depth-first leaf order"):
        validate(broken)


def test_validate_refuses_a_half_covered_struct(index):
    broken = json.loads(serialise(index))
    broken["columns"] = [c for c in broken["columns"]
                         if c["path"] != "links.list.element.rel"]
    with pytest.raises(IndexError_, match="half-covered struct"):
        validate(broken)


def test_validate_refuses_a_null_offset(index):
    broken = json.loads(serialise(index))
    broken["columns"][0]["offset"][0] = None
    with pytest.raises(IndexError_, match="JSON integer"):
        validate(broken)


def test_validate_refuses_a_row_count_that_is_not_the_sum(index):
    broken = json.loads(serialise(index))
    broken["num_rows"] += 1
    with pytest.raises(IndexError_, match="sum"):
        validate(broken)


def test_a_requested_column_the_file_lacks_is_named_not_skipped(con, part):
    with pytest.raises(IndexError_, match="not in the footer's schema"):
        build_index(con, str(part), "items.parquet", source_facts(str(part)),
                    columns=["id", "no_such_column"])
    # Which is why the first collection's set cannot be used on a Collection
    # 1 part: the tile column is named differently.
    with pytest.raises(IndexError_, match="s2:mgrs_tile"):
        build_index(con, str(part), "items.parquet", source_facts(str(part)),
                    columns=list(FIRST.index_columns))


# --- 3. what the pipeline does with it ---------------------------------

def test_write_index_for_part_names_it_beside_the_part(part):
    written = write_index_for_part(part, C1, quiet=True)
    assert written == index_path_for(part)
    assert written.name == "items" + INDEX_SUFFIX
    document = json.loads(written.read_text())
    assert document["spec"] == INDEX_SPEC
    assert document["coverage"]["statistics"] == list(C1.index_stats)
    written.unlink()


def test_the_href_is_the_parts_published_url(part):
    """A client will compare this against the part URL it already has."""
    assert published_href(part, C1) == (
        f"{C1.public_base}/year=2026/items.parquet")
    written = write_index_for_part(part, C1, quiet=True)
    assert json.loads(written.read_text())["file"]["href"] == (
        f"{C1.public_base}/year=2026/items.parquet")
    written.unlink()
    # A part staged outside a year directory has no published URL to state.
    assert published_href(Path("/tmp/loose/items.parquet"), C1) \
        == "items.parquet"


def test_a_part_with_no_row_groups_gets_no_index(con, tmp_path):
    """An emptied live part. Every array in the format is parallel to the
    row groups, so a document about none of them is a document about
    nothing."""
    empty = tmp_path / "year=2026" / "live.parquet"
    empty.parent.mkdir(parents=True)
    con.execute(f"COPY ({PART_SQL} LIMIT 0) TO '{empty}' "
                f"(FORMAT PARQUET, COMPRESSION zstd, "
                f"GEOPARQUET_VERSION 'V2')")
    assert write_index_for_part(empty, C1, quiet=True) is None
    assert not index_path_for(empty).exists()


def test_a_rewritten_part_does_not_keep_its_old_index(con, tmp_path):
    """The hazard: a stale index published over new bytes."""
    rewritten = tmp_path / "year=2026" / "live-11.parquet"
    rewritten.parent.mkdir(parents=True)
    con.execute(f"COPY ({PART_SQL}) TO '{rewritten}' "
                f"(FORMAT PARQUET, COMPRESSION zstd, ROW_GROUP_SIZE 9, "
                f"GEOPARQUET_VERSION 'V2')")
    first = write_index_for_part(rewritten, C1, quiet=True)
    before = json.loads(first.read_text())
    # Rewrite it shorter, as a fold does.
    con.execute(f"COPY ({PART_SQL} LIMIT 11) TO '{rewritten}' "
                f"(FORMAT PARQUET, COMPRESSION zstd, ROW_GROUP_SIZE 9, "
                f"GEOPARQUET_VERSION 'V2')")
    after = json.loads(write_index_for_part(rewritten, C1, quiet=True).read_text())
    assert after["num_rows"] == 11
    assert after["num_rows"] != before["num_rows"]
    assert after["file"]["byte_length"] != before["file"]["byte_length"]

    # And if the regeneration cannot happen, no index is left behind at all
    # rather than the previous one.
    with pytest.raises(IndexError_):
        write_index_for_part(rewritten, FIRST, quiet=True)
    assert not index_path_for(rewritten).exists()


def test_both_collections_cover_what_a_search_and_the_explorer_need():
    search = {"id", "datetime", "bbox", "geometry", "eo:cloud_cover",
              "thumbnail_url", "links", "platform", "constellation"}
    for config in (C1, FIRST):
        covered = set(config.index_columns)
        assert search <= covered, config.id
        # The explorer's extras, so one file can serve both readers.
        assert {config.tile_column, "s2:nodata_pixel_percentage",
                "s2:processing_baseline"} <= covered, config.id
        # `assets` is a JSON string of ~18 KB a row and nothing plans by it.
        assert "assets" not in covered, config.id
        assert set(config.index_stats) <= covered, config.id
        assert config.tile_column in config.index_stats, config.id
        # The geometry column's extent is a bounding box, not a min/max of
        # WKB, so it is not in the statistics set.
        assert "geometry" not in config.index_stats, config.id


# --- 4. the STAC binding -----------------------------------------------

@pytest.fixture
def year_with_parts(tmp_path, con) -> Path:
    """A staged year as the refresh leaves it: an archive and three monthly
    tails, an index beside two of them and deliberately none beside the
    third."""
    year_dir = tmp_path / "year=2026"
    year_dir.mkdir(parents=True)
    for name, indexed in (("items.parquet", True), ("live-09.parquet", True),
                          ("live-10.parquet", False)):
        path = year_dir / name
        con.execute(f"COPY ({PART_SQL}) TO '{path}' "
                    f"(FORMAT PARQUET, COMPRESSION zstd, ROW_GROUP_SIZE 9, "
                    f"GEOPARQUET_VERSION 'V2')")
        if indexed:
            write_index_for_part(path, C1, quiet=True)
    return year_dir


def test_an_index_is_advertised_only_where_one_exists(year_with_parts, con):
    """Presence is a per-part fact, which is why `cng:indexes` is the binding
    and a key convention is not."""
    parts = discover(year_with_parts, 2026, remote_baseline=False, config=C1)
    assert {p["name"]: p["index"] for p in parts} == {
        "items.parquet": True, "live-09.parquet": True,
        "live-10.parquet": False}

    item = build_item(item_connection(), 2026, parts, config=C1)
    assets = item["assets"]
    assert set(assets) == {"data", "data-index", "live-09", "live-09-index",
                           "live-10"}

    # Every slice of the items table carries exactly ["data"] -- one extra
    # token and the consumer stops reading it as a slice of that table.
    for key in ("data", "live-09", "live-10"):
        assert assets[key]["roles"] == ["data"], key
    # No two assets point at the same object.
    hrefs = [a["href"] for a in assets.values()]
    assert len(set(hrefs)) == len(hrefs)

    index_asset = assets["data-index"]
    assert index_asset["href"] == "./items.pqidx.json"
    assert index_asset["type"] == "application/json"
    # Both tokens, per the draft's section 8. `index` is what a client
    # matches on; `metadata` is what stops an older STAC client classing the
    # file as data and trying to read it as part of the table. An index
    # asset must therefore NOT look like a data slice.
    assert index_asset["roles"] == ["index", "metadata"]
    assert "data" not in index_asset["roles"]
    assert index_asset["cng:indexes"] == "data"
    assert index_asset["cng:index_spec"] == INDEX_SPEC
    # The binding names the data asset's KEY, and that key is really there.
    assert index_asset["cng:indexes"] in assets
    assert assets["live-09-index"]["cng:indexes"] == "live-09"
    # No file:size: a client fetches the document whole, and a size the next
    # rebuild changed is one more thing that can be wrong.
    assert "file:size" not in index_asset


def test_index_asset_hrefs_name_real_files(year_with_parts, con):
    parts = discover(year_with_parts, 2026, remote_baseline=False, config=C1)
    item = build_item(item_connection(), 2026, parts, config=C1)
    for key, asset in item["assets"].items():
        if not key.endswith("-index"):
            continue
        assert (year_with_parts / asset["href"].removeprefix("./")).is_file()


def test_index_name_pairs_with_the_part(year_with_parts):
    assert index_name("items.parquet") == "items.pqidx.json"
    assert index_name("live-11.parquet") == "live-11.pqidx.json"


def test_a_probe_that_cannot_answer_keeps_what_was_recorded(tmp_path, con):
    """The same rule the row-count fallback follows: a bad minute on the
    network must not take a published index out of the record."""
    from make_items import ABSENT, PRESENT, UNKNOWN

    year_dir = tmp_path / "year=2026"
    year_dir.mkdir(parents=True)
    committed = {
        "type": "Feature", "id": "2026", "bbox": [0, 0, 1, 1],
        "properties": {"start_datetime": "2026-01-01T00:00:00Z",
                       "end_datetime": "2026-02-01T00:00:00Z",
                       "table:row_count": 40, "s2:platforms": ["sentinel-2a"]},
        "assets": {
            "data": {"href": "./items.parquet", "table:row_count": 40,
                     "start_datetime": "2026-01-01T00:00:00Z",
                     "end_datetime": "2026-02-01T00:00:00Z",
                     "file:size": 1234},
            "data-index": {"href": "./items.pqidx.json",
                           "roles": ["index", "metadata"],
                           "cng:indexes": "data",
                           "cng:index_spec": INDEX_SPEC},
        },
    }
    assert recorded_index(committed, "data") is True
    assert recorded_index(committed, "live-09") is False
    assert recorded_index(None, "data") is False

    # The part answers, its index does not: keep what the item recorded.
    def probe(url):
        return (UNKNOWN, None) if url.endswith(INDEX_SUFFIX) else (PRESENT, 99)

    parts = discover(year_dir, 2026, True, committed, probe, config=C1)
    assert [p["index"] for p in parts if p["key"] == "data"] == [True]

    # An index that is plainly not there (404) is not advertised, even when
    # the item named one: that is a file the record has lost, and claiming
    # it costs every client a wasted request.
    def gone(url):
        return (ABSENT, None) if url.endswith(INDEX_SUFFIX) else (PRESENT, 99)

    parts = discover(year_dir, 2026, True, committed, gone, config=C1)
    assert [p["index"] for p in parts if p["key"] == "data"] == [False]
