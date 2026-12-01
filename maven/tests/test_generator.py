import contextlib
import http.client
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from contextlib import AbstractContextManager
from email.message import Message
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from urllib.error import HTTPError

import pytest

HERE = Path(__file__).parent
FIXTURES = HERE / "fixtures"
SCRIPT = HERE.parent / "flatpak-maven-generator.py"
M2_REPOS = [
    "--repo",
    "central=https://repo.example.org/maven2",
    "--repo",
    "other=https://other.example.org/m2/",
]


def load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location("flatpak_maven_generator", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gen = load_generator()


def run(*args: object) -> int:
    return int(gen.main([str(arg) for arg in args]))


def golden(name: str) -> list[dict[str, str]]:
    sources: list[dict[str, str]] = json.loads((FIXTURES / name).read_text())
    return sources


def ivy_cache(tmp_path: Path) -> Path:
    cache = tmp_path / "ivy"
    shutil.copytree(FIXTURES / "ivy-cache", cache)
    return cache


def m2_repo(tmp_path: Path) -> Path:
    tree = tmp_path / "m2"
    shutil.copytree(FIXTURES / "m2-repo", tree)
    return tree


def run_ivy(cache: Path, tmp_path: Path, *extra: object) -> int:
    return run("--from", "ivy", cache, "--output", tmp_path / "out.json", *extra)


def run_m2(tree: Path, tmp_path: Path, *extra: object) -> int:
    return run(
        "--from", "m2", tree, *M2_REPOS, "--output", tmp_path / "out.json", *extra
    )


def add_ivydata(cache: Path, org: str, module: str, version: str, text: str) -> Path:
    directory = cache / org / module
    directory.mkdir(parents=True, exist_ok=True)
    data = directory / f"ivydata-{version}.properties"
    data.write_text(text)
    return data


# Golden output


def test_ivy_golden(tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    settings = tmp_path / "ivysettings-offline.xml"
    code = run(
        "--from", "ivy", FIXTURES / "ivy-cache",
        "--output", out, "--emit-settings", settings,
    )  # fmt: skip
    assert code == 0
    assert json.loads(out.read_text()) == golden("ivy-expected.json")
    assert settings.read_text() == (FIXTURES / "ivysettings-expected.xml").read_text()


def test_m2_golden(tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    settings = tmp_path / "settings.xml"
    code = run(
        "--from", "m2", FIXTURES / "m2-repo", *M2_REPOS,
        "--dest-prefix", "repo", "--output", out, "--emit-settings", settings,
    )  # fmt: skip
    assert code == 0
    assert json.loads(out.read_text()) == golden("m2-expected.json")
    assert settings.read_text() == (FIXTURES / "settings-expected.xml").read_text()


def test_output_is_byte_exact_and_idempotent(tmp_path: Path) -> None:
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    for out in (first, second):
        assert run("--from", "ivy", FIXTURES / "ivy-cache", "--output", out) == 0
    assert first.read_bytes() == second.read_bytes()
    assert first.read_text() == (FIXTURES / "ivy-expected.json").read_text()


def test_output_is_sorted_whatever_the_input_order(tmp_path: Path) -> None:
    files = []
    for name in ("b", "a", "c"):
        path = tmp_path / name
        path.write_text(name)
        files.append(path)
    artifacts = [
        gen.Artifact(
            f"https://x.example/{p.name}/{p.name}.jar", f"{p.name}/{p.name}.jar", p
        )
        for p in files
    ]
    forward = gen.to_sources(artifacts, "repo")
    backward = gen.to_sources(artifacts[::-1], "repo")
    assert forward == backward
    urls = [source["url"] for source in forward]
    assert urls == sorted(urls)


def test_m2_default_repo_is_central(tmp_path: Path) -> None:
    tree = m2_repo(tmp_path)
    shutil.rmtree(tree / "org/junit")
    out = tmp_path / "out.json"
    assert run("--from", "m2", tree, "--output", out) == 0
    urls = [s["url"] for s in json.loads(out.read_text())]
    assert all(u.startswith("https://repo.maven.apache.org/maven2/org/") for u in urls)


def test_m2_unknown_repository_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run(
        "--from", "m2", FIXTURES / "m2-repo",
        "--repo", "central=https://repo.example.org/maven2",
        "--output", tmp_path / "out.json",
    )  # fmt: skip
    assert code == 1
    err = capsys.readouterr().err
    assert "unknown repository id 'other'" in err
    assert "_remote.repositories" in err
    assert not (tmp_path / "out.json").exists()


def test_m2_listed_file_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    (tree / "org/apache/apache/30/apache-30.pom").unlink()
    assert run_m2(tree, tmp_path) == 1
    assert "apache-30.pom is listed but missing" in capsys.readouterr().err


def test_m2_classifiers(tmp_path: Path) -> None:
    tree = m2_repo(tmp_path)
    directory = tree / "org/apache/commons/commons-lang3/3.14.0"
    for name in ("commons-lang3-3.14.0-sources.jar", "commons-lang3-3.14.0-tests.jar"):
        (directory / name).write_text(name)
    with (directory / "_remote.repositories").open("a") as stream:
        stream.write("commons-lang3-3.14.0-sources.jar>central=\n")
        stream.write("commons-lang3-3.14.0-tests.jar>other=\n")
    assert run_m2(tree, tmp_path) == 0
    sources = json.loads((tmp_path / "out.json").read_text())
    by_name = {s["dest-filename"]: s["url"] for s in sources}
    assert by_name["commons-lang3-3.14.0-sources.jar"].startswith(
        "https://repo.example.org/maven2/org/apache/commons/commons-lang3/3.14.0/"
    )
    assert by_name["commons-lang3-3.14.0-tests.jar"].startswith(
        "https://other.example.org/m2/org/apache/commons/commons-lang3/3.14.0/"
    )


# Cache content that the generator cannot reproduce must not pass silently


def test_m2_untracked_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    untracked = tree / "org/x/y/1.0"
    untracked.mkdir(parents=True)
    (untracked / "y-1.0.jar").write_text("jar")
    assert run_m2(tree, tmp_path) == 1
    err = capsys.readouterr().err
    assert "y-1.0.jar" in err
    assert "no _remote.repositories entry accounts for" in err
    assert not (tmp_path / "out.json").exists()


def test_m2_untracked_file_in_tracked_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    (tree / "org/apache/apache/30/apache-30.jar").write_text("jar")
    assert run_m2(tree, tmp_path) == 1
    assert "apache-30.jar" in capsys.readouterr().err


def test_m2_metadata_is_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    (tree / "org/apache/maven/plugins").mkdir(parents=True)
    (tree / "org/apache/maven/plugins/maven-metadata-central.xml").write_text("<m/>")
    assert run_m2(tree, tmp_path) == 0
    err = capsys.readouterr().err
    assert "warning:" in err
    assert "maven-metadata-central.xml" in err
    assert "version ranges" in err


def test_m2_bookkeeping_files_are_ignored(tmp_path: Path) -> None:
    tree = m2_repo(tmp_path)
    # The fixture already has .lastUpdated, .sha1 and resolver-status.properties
    assert (tree / "org/apache/apache/30/apache-30.pom.lastUpdated").is_file()
    assert (tree / "org/apache/apache/30/resolver-status.properties").is_file()
    (tree / ".meta").mkdir()
    (tree / ".meta/prefixes-central.txt").write_text("/org/apache\n")
    assert run_m2(tree, tmp_path) == 0
    urls = {s["url"] for s in json.loads((tmp_path / "out.json").read_text())}
    assert urls == {s["url"] for s in golden("m2-expected.json")}


def test_m2_local_install_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    tracking = tree / "org/apache/apache/30/_remote.repositories"
    tracking.write_text(tracking.read_text().replace("central=", "="))
    assert run_m2(tree, tmp_path) == 1
    assert "installed locally" in capsys.readouterr().err


def test_ivy_exists_flag_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    lines = [ln for ln in data.read_text().splitlines() if ".exists=" not in ln]
    data.write_text("\n".join(lines) + "\n")
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert "no exists flag" in err
    assert "ivydata-30.properties" in err


def test_ivy_module_without_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    add_ivydata(cache, "org.example", "lib", "1.0", "resolver=x\n")
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert "records no existing remote artifact" in err
    assert "ivydata-1.0.properties" in err


def test_ivy_missing_artifact_is_skipped(tmp_path: Path) -> None:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    with data.open("a") as stream:
        stream.write("artifact\\:apache\\#sources\\#jar\\#1.exists=false\n")
    assert run_ivy(cache, tmp_path) == 0
    assert json.loads((tmp_path / "out.json").read_text()) == golden(
        "ivy-expected.json"
    )


@pytest.mark.parametrize("version", ["latest.release", "[1.0,2.0)", "1.+"])
def test_ivy_dynamic_revision(
    version: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    add_ivydata(cache, "org.example", "lib", version, "resolver=x\n")
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert "dynamic revision" in err
    assert version in err


def test_snapshots_are_always_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    snap = tree / "org/example/lib/1.0-SNAPSHOT"
    snap.mkdir(parents=True)
    (snap / "lib-1.0-SNAPSHOT.pom").write_text("dummy")
    (snap / "_remote.repositories").write_text("lib-1.0-SNAPSHOT.pom>central=\n")
    assert run_m2(tree, tmp_path) == 1
    assert "SNAPSHOT" in capsys.readouterr().err

    cache = ivy_cache(tmp_path)
    url = "https://repo.example.org/maven2/org/example/lib/1.0-SNAPSHOT/lib-1.0-SNAPSHOT.pom"
    add_ivydata(
        cache, "org.example", "lib", "1.0-SNAPSHOT",
        f"artifact\\:lib\\#pom\\#1.exists=true\nartifact\\:lib\\#pom\\#1.location={url}\n",
    )  # fmt: skip
    assert run_ivy(cache, tmp_path) == 1
    assert "SNAPSHOT" in capsys.readouterr().err


def test_allow_snapshots_option_is_gone() -> None:
    with pytest.raises(SystemExit) as info:
        gen.main(["--from", "ivy", "x", "--allow-snapshots"])
    assert info.value.code == 1


# Paths and URLs that come from the cache are untrusted


@pytest.mark.parametrize(
    "name", ["../../../../secret.txt", "/etc/hostname", "a\\b.pom", "..", "."]
)
def test_m2_rejects_path_tricks(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    with (tree / "org/apache/apache/30/_remote.repositories").open("a") as stream:
        stream.write(f"{name}>central=\n")
    assert run_m2(tree, tmp_path) == 1
    assert "invalid file name" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_m2_rejects_symlink_out_of_the_cache(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("secret")
    tree = m2_repo(tmp_path)
    directory = tree / "org/apache/apache/30"
    (directory / "link.jar").symlink_to(secret)
    with (directory / "_remote.repositories").open("a") as stream:
        stream.write("link.jar>central=\n")
    assert run_m2(tree, tmp_path) == 1
    assert "resolves outside" in capsys.readouterr().err


def test_ivy_rejects_dot_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    add_ivydata(cache, "org.example", "lib", ".", "resolver=x\n")
    assert run_ivy(cache, tmp_path) == 1
    assert "invalid version" in capsys.readouterr().err


@pytest.mark.parametrize(
    "prefix", ["", "/", "/abs", "../x", "a/../b", "a b", 'a&"b', "a//b", "$HOME"]
)
def test_dest_prefix_is_validated(
    prefix: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_ivy(FIXTURES / "ivy-cache", tmp_path, "--dest-prefix", prefix) == 1
    assert "invalid --dest-prefix" in capsys.readouterr().err
    assert not (tmp_path / "out.json").exists()


def test_dest_prefix_trailing_slash_and_nesting(tmp_path: Path) -> None:
    assert run_ivy(FIXTURES / "ivy-cache", tmp_path, "--dest-prefix", "a/b-c_1.0/") == 0
    dests = {s["dest"] for s in json.loads((tmp_path / "out.json").read_text())}
    assert all(d.startswith("a/b-c_1.0/org/") for d in dests)


def location_cache(tmp_path: Path, location: str) -> Path:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    original = "https\\://repo.example.org/maven2/org/apache/apache/30/apache-30.pom"
    data.write_text(data.read_text().replace(original, location))
    return cache


@pytest.mark.parametrize(
    "location",
    [
        "httpx\\://repo.example.org/org/apache/apache/30/apache-30.pom",
        "file\\:/home/u/.m2/org/apache/apache/30/apache-30.pom",
        "ftp\\://repo.example.org/org/apache/apache/30/apache-30.pom",
    ],
)
def test_ivy_rejects_other_schemes(
    location: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_ivy(location_cache(tmp_path, location), tmp_path) == 1
    assert "not an https URL" in capsys.readouterr().err


def test_ivy_http_needs_opt_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = location_cache(
        tmp_path, "http\\://repo.example.org/maven2/org/apache/apache/30/apache-30.pom"
    )
    assert run_ivy(cache, tmp_path) == 1
    assert "--allow-http" in capsys.readouterr().err
    assert run_ivy(cache, tmp_path, "--allow-http") == 0
    urls = [s["url"] for s in json.loads((tmp_path / "out.json").read_text())]
    assert "http://repo.example.org/maven2/org/apache/apache/30/apache-30.pom" in urls


@pytest.mark.parametrize(
    "location",
    [
        "https\\://user\\:secret@repo.example.org/maven2/org/apache/apache/30/apache-30.pom",
        "https\\://repo.example.org/maven2/org/apache/apache/30/apache-30.pom?token\\=1",
        "https\\://repo.example.org/maven2/org/apache/apache/30/apache-30.pom\\#frag",
    ],
)
def test_ivy_rejects_credentials_query_fragment(
    location: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_ivy(location_cache(tmp_path, location), tmp_path) == 1
    err = capsys.readouterr().err
    assert "credentials" in err or "query or fragment" in err
    assert "secret" not in err
    assert "token" not in err


def test_ivy_malformed_url_is_not_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = location_cache(tmp_path, "http\\://[bad/org/apache/apache/30/apache-30.pom")
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert err.startswith("error:")
    assert "invalid URL" in err
    assert "Traceback" not in err


@pytest.mark.parametrize(
    "repo", ["central", "=https://x.example", "central=", "a=ftp://x.example", "a=/tmp"]
)
def test_invalid_repo_option(
    repo: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = run("--from", "m2", FIXTURES / "m2-repo", "--repo", repo,
               "--output", tmp_path / "o.json")  # fmt: skip
    assert code == 1
    assert capsys.readouterr().err.startswith("error:")


# Ivy and m2 edge cases


def test_ivy_duplicate_destination_takes_the_smallest_url(tmp_path: Path) -> None:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    mirror = "https\\://a.example.net/mirror/org/apache/apache/30/apache-30.pom"
    with data.open("a") as stream:
        stream.write("artifact\\:apache\\#mirror\\#pom\\#7.exists=true\n")
        stream.write(f"artifact\\:apache\\#mirror\\#pom\\#7.location={mirror}\n")
    assert run_ivy(cache, tmp_path) == 0
    urls = [s["url"] for s in json.loads((tmp_path / "out.json").read_text())]
    assert "https://a.example.net/mirror/org/apache/apache/30/apache-30.pom" in urls
    assert (
        "https://repo.example.org/maven2/org/apache/apache/30/apache-30.pom" not in urls
    )


def test_same_destination_with_different_content(tmp_path: Path) -> None:
    first, second = tmp_path / "one", tmp_path / "two"
    first.write_text("one")
    second.write_text("two")
    artifacts = [
        gen.Artifact("https://a.example/x/y/1/y-1.jar", "x/y/1/y-1.jar", first),
        gen.Artifact("https://b.example/x/y/1/y-1.jar", "x/y/1/y-1.jar", second),
    ]
    with pytest.raises(gen.GeneratorError, match="different content"):
        gen.to_sources(artifacts, "repo")


def test_ivy_several_different_cached_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    module = cache / "org.apache.commons/commons-lang3"
    (module / "other").mkdir()
    (module / "other/commons-lang3-3.14.0.jar").write_text("different")
    assert run_ivy(cache, tmp_path) == 1
    assert "several different cached files" in capsys.readouterr().err


def test_ivy_missing_origin_location(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    lines = [ln for ln in data.read_text().splitlines() if ".location=" not in ln]
    data.write_text("\n".join(lines) + "\n")
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert "no origin location" in err
    assert "ivydata-30.properties" in err


def test_ivy_no_derivable_root(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    data.write_text(data.read_text().replace("/org/apache/apache/30/", "/flat/"))
    assert run_ivy(cache, tmp_path) == 1
    err = capsys.readouterr().err
    assert "cannot derive a repository root" in err
    assert "https://repo.example.org/maven2/flat/apache-30.pom" in err


def test_ivy_missing_cached_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cache = ivy_cache(tmp_path)
    (cache / "org.apache/apache/ivy-30.xml.original").unlink()
    assert run_ivy(cache, tmp_path) == 1
    assert "no cached file for" in capsys.readouterr().err


def test_ivy_rejects_repo_option(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--from", "ivy", FIXTURES / "ivy-cache", "--repo", "a=https://x.example"]
    assert run(*args, "--output", tmp_path / "o.json") == 1
    assert "--repo" in capsys.readouterr().err


def test_empty_cache_dir(tmp_path: Path) -> None:
    assert run("--from", "ivy", tmp_path, "--output", tmp_path / "o.json") == 1
    assert run("--from", "m2", tmp_path, "--output", tmp_path / "o.json") == 1


def test_usage_error_exits_1() -> None:
    with pytest.raises(SystemExit) as info:
        gen.main(["--from", "gradle", "x"])
    assert info.value.code == 1


# Error reporting and output


def test_malformed_tracking_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    tracking = tree / "org/apache/apache/30/_remote.repositories"
    with tracking.open("a") as stream:
        stream.write("no-separator-here\n")
    assert run_m2(tree, tmp_path) == 1
    err = capsys.readouterr().err
    assert "_remote.repositories:3: malformed line" in err


def test_errors_name_the_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = m2_repo(tmp_path)
    tracking = tree / "org/apache/apache/30/_remote.repositories"
    tracking.write_bytes(b"\xff\xfe\x00 not utf-8\n")
    assert run_m2(tree, tmp_path) == 1
    assert str(tracking) in capsys.readouterr().err

    cache = ivy_cache(tmp_path)
    data = cache / "org.apache/apache/ivydata-30.properties"
    data.write_bytes(b"artifact=\xff\xfe\n")
    assert run_ivy(cache, tmp_path) == 1
    assert str(data) in capsys.readouterr().err


def test_output_is_written_all_or_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out.json"
    out.write_text("previous")
    code = run(
        "--from", "ivy", FIXTURES / "ivy-cache", "--output", out,
        "--emit-settings", tmp_path / "missing-dir" / "settings.xml",
    )  # fmt: skip
    assert code == 1
    assert "cannot write the output" in capsys.readouterr().err
    assert out.read_text() == "previous"
    assert not list(tmp_path.glob(".*.tmp"))


# Java properties


def test_parse_properties_escapes() -> None:
    text = "#c\nartifact\\:a\\#b.location=https\\://x/y\nresolver = central\n"
    assert gen.parse_properties(text) == {
        "artifact:a#b.location": "https://x/y",
        "resolver": "central",
    }


def test_parse_properties_unicode_and_control_escapes() -> None:
    text = "k=caf\\u00e9\\tx\\ny\nemoji=\\ud83d\\ude00\nsp\\ key=a\\ b\n"
    assert gen.parse_properties(text) == {
        "k": "caf\u00e9\tx\ny",
        "emoji": "\U0001f600",
        "sp key": "a b",
    }


def test_parse_properties_continuation_and_separators() -> None:
    text = "a=one \\\n    two\nb: three\nc four\nd\ne=\n"
    assert gen.parse_properties(text) == {
        "a": "one two",
        "b": "three",
        "c": "four",
        "d": "",
        "e": "",
    }


def test_parse_properties_comments_and_line_endings() -> None:
    text = "# comment \\\nnext=1\r\n! other\r\nlast=2\r"
    assert gen.parse_properties(text) == {"next": "1", "last": "2"}


def test_parse_properties_even_backslashes_do_not_continue() -> None:
    assert gen.parse_properties("a=x\\\\\nb=y\n") == {"a": "x\\", "b": "y"}


@pytest.mark.parametrize("text", ["a=\\u12\n", "a=\\uZZZZ\n", "a=\\ud83d\n"])
def test_parse_properties_malformed_unicode(text: str) -> None:
    with pytest.raises(gen.GeneratorError):
        gen.parse_properties(text)


# --verify


def test_verify_ok_and_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    expected = {s["url"]: s["sha256"] for s in golden("m2-expected.json")}
    monkeypatch.setattr(gen, "fetch_sha256", lambda url: expected[url])
    args = ["--from", "m2", FIXTURES / "m2-repo", *M2_REPOS, "--verify"]
    assert run(*args, "--output", tmp_path / "o.json") == 0

    bad = next(iter(expected))
    monkeypatch.setattr(
        gen, "fetch_sha256", lambda url: "0" * 64 if url == bad else expected[url]
    )
    assert run(*args, "--output", tmp_path / "o2.json") == 1
    err = capsys.readouterr().err
    assert f"{bad}: sha256 mismatch" in err
    assert not (tmp_path / "o2.json").exists()


class FakeResponse:
    """The body of a response: chunks, or exceptions raised while reading."""

    def __init__(self, chunks: list[bytes | Exception]) -> None:
        self.chunks = list(chunks)

    def read(self, size: int = -1) -> bytes:
        if not self.chunks:
            return b""
        chunk = self.chunks.pop(0)
        if isinstance(chunk, Exception):
            raise chunk
        return chunk


@contextlib.contextmanager
def opened(response: FakeResponse) -> Generator[FakeResponse]:
    yield response


def http_error(code: int, retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError("https://x.example/a", code, "status", headers, None)


class Network:
    """Replaces urlopen with a script of results and records the sleeps."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, results: list[Any]) -> None:
        self.results = list(results)
        self.calls = 0
        self.sleeps: list[float] = []
        monkeypatch.setattr(gen.urllib.request, "urlopen", self.urlopen)
        monkeypatch.setattr(gen, "time", SimpleNamespace(sleep=self.sleeps.append))
        monkeypatch.setattr(
            gen, "random", SimpleNamespace(uniform=lambda low, high: 1.0)
        )

    def urlopen(
        self, request: object, timeout: float = 0
    ) -> AbstractContextManager[FakeResponse]:
        self.calls += 1
        result = self.results.pop(0) if self.results else self.results_last
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, FakeResponse)
        return opened(result)

    results_last: Any = http_error(503)


SHA_OF_ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_fetch_retries_status_codes_with_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    net = Network(
        monkeypatch, [http_error(503), http_error(429), FakeResponse([b"ab", b"c"])]
    )
    assert gen.fetch_sha256("https://x.example/a") == SHA_OF_ABC
    assert net.calls == 3
    assert net.sleeps == [2.0, 4.0]


def test_fetch_honours_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Network(monkeypatch, [http_error(429, "30"), FakeResponse([b"abc"])])
    assert gen.fetch_sha256("https://x.example/a") == SHA_OF_ABC
    assert net.sleeps == [30.0]


def test_fetch_caps_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Network(monkeypatch, [http_error(503, "86400"), FakeResponse([b"abc"])])
    gen.fetch_sha256("https://x.example/a")
    assert net.sleeps == [gen.MAX_RETRY_AFTER]


def test_fetch_retries_errors_while_reading_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    net = Network(
        monkeypatch,
        [
            FakeResponse([b"ab", http.client.IncompleteRead(b"ab", 10)]),
            FakeResponse([b"a", ConnectionResetError(104, "Connection reset by peer")]),
            FakeResponse([b"abc"]),
        ],
    )
    assert gen.fetch_sha256("https://x.example/a") == SHA_OF_ABC
    assert net.calls == 3


def test_fetch_does_not_retry_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Network(monkeypatch, [http_error(404)])
    with pytest.raises(
        gen.GeneratorError, match=re.escape("https://x.example/a: HTTP 404")
    ):
        gen.fetch_sha256("https://x.example/a")
    assert net.calls == 1
    assert net.sleeps == []


def test_fetch_gives_up_and_names_the_url(monkeypatch: pytest.MonkeyPatch) -> None:
    net = Network(monkeypatch, [ConnectionResetError(104, "Connection reset by peer")])
    net.results_last = ConnectionResetError(104, "Connection reset by peer")
    with pytest.raises(gen.GeneratorError) as info:
        gen.fetch_sha256("https://x.example/a")
    message = str(info.value)
    assert message.startswith("https://x.example/a:")
    assert "Connection reset by peer" in message
    assert f"gave up after {gen.MAX_ATTEMPTS} attempts" in message
    assert net.calls == gen.MAX_ATTEMPTS


def test_verify_reports_every_problem(monkeypatch: pytest.MonkeyPatch) -> None:
    def fetch(url: str) -> str:
        if url.endswith("/a"):
            raise http.client.IncompleteRead(b"")
        if url.endswith("/b"):
            raise gen.GeneratorError(f"{url}: HTTP 404")
        return "0" * 64

    monkeypatch.setattr(gen, "fetch_sha256", fetch)
    sources = [
        {"url": f"https://x.example/{name}", "sha256": "1" * 64}
        for name in ("a", "b", "c")
    ]
    with pytest.raises(gen.GeneratorError) as info:
        gen.verify_sources(sources)
    message = str(info.value)
    assert "https://x.example/a" in message
    assert "https://x.example/b: HTTP 404" in message
    assert "https://x.example/c: sha256 mismatch" in message


def test_script_exit_codes(tmp_path: Path) -> None:
    ok = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--from", "ivy", str(FIXTURES / "ivy-cache"),
         "--output", str(tmp_path / "o.json")],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert ok.returncode == 0
    bad = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--from", "ivy", str(tmp_path / "missing")],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert bad.returncode == 1
    assert "not a directory" in bad.stderr
