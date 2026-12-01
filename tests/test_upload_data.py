#!/usr/bin/env python3
"""The data upload contract: two gates, and no reimplementation.

tools/upload_data.py walks a staging directory that sits outside the published
catalog. It admits a file only when both gates pass. The path gate admits only
files under data_dir. The extension gate admits only the suffixes in
PUBLISHABLE_SUFFIXES.

This gate also checks that the script refuses an unedited config and that it
exits with a message when data_dir is absent.

No network, no AWS, no credentials -- the one aws_session check below builds
a boto3.Session object (which makes no call and needs no real secret) to
check which credential source it picked, exactly as tests/test_publish.py
does for the same function.

Run: python3 tests/test_upload_data.py
"""
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import upload_data  # noqa: E402
from upload_data import (  # noqa: E402
    PUBLISHABLE_SUFFIXES,
    collect_data_uploads,
    data_root,
    is_data_publishable,
    unedited_sentinels,
    upload_waves,
)

errors: list[str] = []


def check(condition: bool, message: str) -> None:
    if not condition:
        errors.append(message)


def write(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def exit_message(call) -> str:
    """Run a call that must exit, and return the message it exits with."""
    out, err = io.StringIO(), io.StringIO()
    try:
        with redirect_stdout(out), redirect_stderr(err):
            call()
    except SystemExit as exc:
        return str(exc.code)
    return ""


# --- the gate's own dependencies ---------------------------------------
# This script and the tool it tests run in the `gates` CI job, which
# installs rashid and stac-check and nothing else -- no duckdb, no pyarrow.
# So upload_data.py may not reach, even transitively, anything that needs
# them. It names the footer index's suffix, and the tool that writes one
# imports duckdb at module level; taking that constant from there made the
# whole publish gate fail to import. The constant lives in s2_collections
# instead, which is stdlib only, and this is the check that keeps it there.
guard = """
import builtins, sys
blocked = {"duckdb", "pyarrow", "boto3", "yaml"}
real = builtins.__import__
def guarded(name, *a, **k):
    if name.split(".")[0] in blocked:
        raise ModuleNotFoundError("No module named %r" % name)
    return real(name, *a, **k)
builtins.__import__ = guarded
sys.path.insert(0, "tools")
import upload_data
assert upload_data.SIDECAR_SUFFIXES
print("ok")
"""
probe = subprocess.run([sys.executable, "-c", guard], cwd=ROOT,
                       capture_output=True, text=True)
check(probe.returncode == 0 and probe.stdout.strip() == "ok",
      "upload_data.py must import with no duckdb or pyarrow installed, "
      f"because the gate job has neither:\n{probe.stderr[-900:]}")

# --- the extension allow-list ------------------------------------------
check(".parquet" in PUBLISHABLE_SUFFIXES, "parquet is publishable")
check(".pmtiles" in PUBLISHABLE_SUFFIXES, "pmtiles is publishable")
check(".geojson" not in PUBLISHABLE_SUFFIXES, "geojson scratch never uploads")
check(is_data_publishable(Path("c1/year=2025/items.idx.json")),
      "a search sidecar uploads beside its part")
check(is_data_publishable(Path("c1/year=2025/items.pqidx.json")),
      "a cng-pqidx footer index uploads beside its part")
check(not is_data_publishable(Path("c1/scratch.json")),
      "a plain .json still never uploads")
check(not is_data_publishable(Path("c1/year=2025/items.pqidx.json.tmp")),
      "a half-written footer index never uploads")
check(is_data_publishable(Path("a/roads.parquet")), "parquet passes")
check(is_data_publishable(Path("a/roads.PARQUET")), "suffix case is ignored")
check(is_data_publishable(Path("a/tiles.pmtiles")), "pmtiles passes")
check(not is_data_publishable(Path("a/scratch.geojson")), "geojson is barred")
check(not is_data_publishable(Path("a/notes.md")), "markdown is barred")
check(not is_data_publishable(Path("a/roads.parquet.tmp")), "tmp is barred")
check(not is_data_publishable(Path("a/.hidden/x.parquet")), "dotdir is barred")

# --- the path gate and the walk ----------------------------------------
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)

    # Staged data. Both gates pass for the first two.
    write(root / "staging/roads/part-0.parquet")
    write(root / "staging/roads/part-1.parquet")
    write(root / "staging/tiles/roads.pmtiles")
    write(root / "staging/dem/tile.tif")

    # Staged scratch. The extension gate bars it.
    write(root / "staging/scratch/roads.geojson")
    write(root / "staging/scratch/notes.md")
    write(root / "staging/.work/tmp.parquet")

    # Outside the staging tree. The path gate bars it.
    write(root / "catalog/catalog.json")
    write(root / "elsewhere/stray.parquet")
    write(root / "stray-at-root.pmtiles")

    config = {
        "write_prefix": "s3://a-bucket/a/prefix",
        "public_base": "https://data.example.org/a/prefix",
        "publish_dir": "catalog",
        "data_dir": "staging",
    }
    uploads = collect_data_uploads(config, root)
    keys = {u.key for u in uploads}

    expected = {
        "a/prefix/roads/part-0.parquet",
        "a/prefix/roads/part-1.parquet",
        "a/prefix/tiles/roads.pmtiles",
        "a/prefix/dem/tile.tif",
    }
    check(keys == expected, f"upload set wrong.\n  extra:   {keys - expected}"
                            f"\n  missing: {expected - keys}")

    # Content types come from publish.py, not from a second table.
    types = {u.key: u.content_type for u in uploads}
    check(
        types["a/prefix/roads/part-0.parquet"]
        == "application/vnd.apache.parquet",
        "parquet content type comes from publish.py",
    )
    check(
        types["a/prefix/tiles/roads.pmtiles"] == "application/vnd.pmtiles",
        "pmtiles content type comes from publish.py",
    )

    # --- a part and its footer index ----------------------------------
    # Ordering is the whole point here. An index that lands before its part
    # describes bytes that are not there yet, for as long as a multi-gigabyte
    # upload takes; a part that lands first leaves the old index wrong for as
    # long as a small JSON takes. So every index goes in the second wave, and
    # the second wave does not start until the first has finished.
    write(root / "staging/c1/year=2025/items.parquet")
    write(root / "staging/c1/year=2025/items.pqidx.json", "{}")
    write(root / "staging/c1/year=2025/live-11.parquet")
    write(root / "staging/c1/year=2025/live-11.pqidx.json", "{}")
    indexed = collect_data_uploads(config, root)
    first, indexes = upload_waves(indexed)
    check({u.key for u in indexes} == {
        "a/prefix/c1/year=2025/items.pqidx.json",
        "a/prefix/c1/year=2025/live-11.pqidx.json",
    }, f"the second wave is the indexes alone, got {[u.key for u in indexes]}")
    check(not any(u.key.endswith(".pqidx.json") for u in first),
          "no index may go up in the first wave")
    check(len(first) + len(indexes) == len(indexed),
          "the two waves together are every upload, once")
    check({u.key for u in indexed} >= {
        "a/prefix/c1/year=2025/items.parquet",
        "a/prefix/c1/year=2025/items.pqidx.json",
    }, "the walk admits a part and its index")
    check(
        {u.key: u.content_type for u in indexed}[
            "a/prefix/c1/year=2025/items.pqidx.json"] == "application/json",
        "an index is served as application/json",
    )

    # --only names one part and carries that part's index with it, because
    # the caller is s2_build.py --on-part-done and a job that then times out
    # has published everything it finished.
    only = collect_data_uploads(config, root, only="c1/year=2025/items.parquet")
    check({u.key for u in only} == {
        "a/prefix/c1/year=2025/items.parquet",
        "a/prefix/c1/year=2025/items.pqidx.json",
    }, f"--only should carry the sibling index, got {[u.key for u in only]}")
    check([u.key for u in upload_waves(only)[1]]
          == ["a/prefix/c1/year=2025/items.pqidx.json"],
          "--only still puts the index in the second wave")

    # A part with no index staged beside it is just a part.
    write(root / "staging/c1/year=2024/items.parquet")
    lone = collect_data_uploads(config, root, only="c1/year=2024/items.parquet")
    check([u.key for u in lone] == ["a/prefix/c1/year=2024/items.parquet"],
          "--only on a part with no index uploads the part alone")

    # The bare-prefix case: no prefix at all. Re-derived from the first four
    # staged files, so the index fixtures above do not change the expectation.
    for stray in sorted((root / "staging/c1").rglob("*")):
        if stray.is_file():
            stray.unlink()
    flat = dict(config, write_prefix="s3://a-bucket")
    check(
        {u.key for u in collect_data_uploads(flat, root)}
        == {k.removeprefix("a/prefix/") for k in expected},
        "keys are wrong when write_prefix names no prefix",
    )

    # An absolute data_dir works too.
    absolute = dict(config, data_dir=str(root / "staging"))
    check(
        {u.key for u in collect_data_uploads(absolute, root)} == expected,
        "an absolute data_dir walks the same tree",
    )

    # --- --only narrows the walk to one file, through both gates ---------
    one = collect_data_uploads(config, root, only="roads/part-1.parquet")
    check(
        [u.key for u in one] == ["a/prefix/roads/part-1.parquet"],
        f"--only relative to data_dir uploads that file alone: {one}",
    )
    one = collect_data_uploads(
        config, root, only=str(root / "staging/roads/part-1.parquet"))
    check(
        [u.key for u in one] == ["a/prefix/roads/part-1.parquet"],
        f"--only with an absolute path under data_dir: {one}",
    )
    check(
        one[0].content_type == "application/vnd.apache.parquet",
        "--only keeps the content type",
    )
    check(
        "not under data_dir" in exit_message(
            lambda: collect_data_uploads(
                config, root, only=str(root / "elsewhere/stray.parquet"))),
        "--only outside data_dir exits with a message",
    )
    check(
        "no such file" in exit_message(
            lambda: collect_data_uploads(config, root, only="roads/none.parquet")),
        "--only on a missing file exits with a message",
    )
    check(
        "not a publishable" in exit_message(
            lambda: collect_data_uploads(config, root, only="scratch/notes.md")),
        "--only cannot get past the suffix gate",
    )
    check(
        "not a publishable" in exit_message(
            lambda: collect_data_uploads(config, root, only=".work/tmp.parquet")),
        "--only cannot get past the dotdir rule",
    )

    # --- an absent or wrong data_dir exits with a message ---------------
    message = exit_message(lambda: data_root(dict(config, data_dir=""), root))
    check("data_dir" in message, f"an empty data_dir names the key: {message}")
    check("\n" in message, "the empty data_dir message says what to do")

    no_key = {k: v for k, v in config.items() if k != "data_dir"}
    check(
        "data_dir" in exit_message(lambda: data_root(no_key, root)),
        "an absent data_dir names the key",
    )

    missing = dict(config, data_dir="no-such-directory")
    check(
        "does not exist" in exit_message(lambda: data_root(missing, root)),
        "a data_dir that does not exist says so",
    )

# --- the unedited template exits cleanly -------------------------------
# The shipped catalog.publish.yaml sets no data_dir, so main() must report
# that instead of raising a traceback.
argv = sys.argv
sys.argv = ["upload_data.py"]
try:
    message = exit_message(upload_data.main)
finally:
    sys.argv = argv
check("data_dir" in message, f"the template exits on data_dir: {message!r}")

# --- --data-dir overrides an unset config -------------------------------
# CI builds into the checkout; catalog.publish.yaml's data_dir stays unset
# there (the template contract tests/test_upload_data.py enforces above).
# Without --data-dir, main() exits before it ever lists a file. With it, the
# CLI value must win even though the config carries no data_dir at all.
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    write(root / "part-0.parquet")
    no_data_dir_config = {
        "write_prefix": "s3://a-bucket/a/prefix",
        "public_base": "https://data.example.org/a/prefix",
        "publish_dir": "catalog",
        # no data_dir key here -- the exact shape of the unedited template.
    }
    out = io.StringIO()
    argv = sys.argv
    real_load = upload_data.load_config
    upload_data.load_config = lambda *a, **k: no_data_dir_config
    # --force skips the remote listing so the dry run needs no AWS access.
    sys.argv = ["upload_data.py", "--force", "--data-dir", str(root)]
    try:
        with redirect_stdout(out):
            code = upload_data.main()
    finally:
        upload_data.load_config = real_load
        sys.argv = argv
    check(code == 0, f"--data-dir lets the unset config's run succeed, got {code}")
    check(
        f"data_dir:    {root.resolve()}/" in out.getvalue(),
        f"the CLI --data-dir wins over the unset config: {out.getvalue()!r}",
    )

    # --only through main(): a second staged file is not in the run.
    write(root / "part-1.parquet")
    out = io.StringIO()
    upload_data.load_config = lambda *a, **k: no_data_dir_config
    sys.argv = ["upload_data.py", "--force", "--data-dir", str(root),
                "--only", str(root / "part-1.parquet")]
    try:
        with redirect_stdout(out):
            code = upload_data.main()
    finally:
        upload_data.load_config = real_load
        sys.argv = argv
    check(code == 0, f"--only dry run succeeds, got {code}")
    check(
        "1 file(s) staged, 1 to upload" in out.getvalue()
        and "would upload  a/prefix/part-1.parquet" in out.getvalue()
        and "part-0" not in out.getvalue(),
        f"--only uploads that one file: {out.getvalue()!r}",
    )

# --- the AWS session prefers ambient env credentials over the profile --
# configure-aws-credentials puts an assumed OIDC role in the environment;
# building the session from catalog.publish.yaml's named profile instead
# fails outright on a runner where that profile does not exist ("The config
# profile (tge-labs) could not be found"). aws_session must ignore
# the configured profile whenever AWS_ACCESS_KEY_ID is set. Constructing a
# boto3.Session makes no network call and needs no real secret, so this
# stays within the "no network, no AWS, no credentials" rule above.
if importlib.util.find_spec("boto3") is None:
    print("note: boto3 is not installed; skipping the aws_session check")
else:
    old_key = os.environ.get("AWS_ACCESS_KEY_ID")
    os.environ["AWS_ACCESS_KEY_ID"] = "ASIAFAKEFAKEFAKEFAKE"
    try:
        session = upload_data.aws_session({"profile": "no-such-profile-at-all"})
        check(
            session.profile_name == "default",
            "ambient env creds win over a configured (even nonexistent) "
            f"profile, got profile_name={session.profile_name!r}",
        )
    finally:
        if old_key is None:
            os.environ.pop("AWS_ACCESS_KEY_ID", None)
        else:
            os.environ["AWS_ACCESS_KEY_ID"] = old_key

# --- the sentinel guard ------------------------------------------------
check(
    unedited_sentinels({
        "write_prefix": "s3://EXAMPLE-BUCKET/EXAMPLE-PREFIX",
        "public_base": "https://example.invalid/EXAMPLE-PREFIX",
    }) != [],
    "an unedited config is refused",
)

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    write(root / "staging/roads/part-0.parquet")
    sentinel_config = {
        "write_prefix": "s3://EXAMPLE-BUCKET/EXAMPLE-PREFIX",
        "public_base": "https://example.invalid/EXAMPLE-PREFIX",
        "publish_dir": "catalog",
        "data_dir": str(root / "staging"),
    }
    out = io.StringIO()
    argv = sys.argv
    sys.argv = ["upload_data.py", "--confirm"]
    real_load = upload_data.load_config
    upload_data.load_config = lambda *a, **k: sentinel_config
    try:
        with redirect_stdout(out):
            code = upload_data.main()
    finally:
        upload_data.load_config = real_load
        sys.argv = argv
    check(code == 1, f"the sentinel guard refuses to upload, got {code}")
    check(
        "EXAMPLE-BUCKET" in out.getvalue(),
        "the guard names the sentinel it found",
    )

if errors:
    print("\n".join(f"error  {e}" for e in errors))
    raise SystemExit(1)
print("OK: data upload contract holds")
