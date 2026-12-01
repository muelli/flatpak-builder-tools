#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///

from __future__ import annotations

__license__ = "MIT"

import argparse
import hashlib
import http.client
import json
import os
import random
import re
import string
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NoReturn
from xml.sax.saxutils import escape, quoteattr

DEFAULT_REPO = ("central", "https://repo.maven.apache.org/maven2")
RETRY_STATUS = (408, 429, 500, 502, 503, 504)
MAX_ATTEMPTS = 6
MAX_RETRY_AFTER = 120.0
MAX_LISTED_PROBLEMS = 20

# Files next to Maven artifacts that are bookkeeping, not artifacts.
M2_IGNORED_NAMES = ("_remote.repositories", "resolver-status.properties")
M2_IGNORED_SUFFIXES = (".lastUpdated", ".sha1", ".md5", ".sha256", ".sha512")

# Ivy revisions that are not a fixed version: latest.integration, 1.+, [1.0,2.0)
IVY_DYNAMIC_REVISION = re.compile(r"^latest\.|[\[\](),]|\+$")
DEST_PREFIX = re.compile(r"[A-Za-z0-9._+-]+(/[A-Za-z0-9._+-]+)*")
SIMPLE_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "f": "\f"}


class GeneratorError(Exception):
    """An error that is reported on stderr and results in exit code 1."""


class Artifact:
    """A remote file together with its location in the Maven-layout repository."""

    def __init__(self, url: str, m2_path: str, local_file: Path) -> None:
        self.url = url
        self.m2_path = m2_path
        self.local_file = local_file
        self.sha256 = hash_file(local_file)


class ArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        print(f"error: {message}", file=sys.stderr)
        sys.exit(1)


def warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise GeneratorError(f"{path}: {exc}") from exc


def hash_file(path: Path) -> str:
    sha256 = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                sha256.update(chunk)
    except OSError as exc:
        raise GeneratorError(f"{path}: {exc}") from exc
    return sha256.hexdigest()


def is_snapshot(version: str) -> bool:
    return version.endswith("SNAPSHOT")


# Validation of everything that ends up in the output


def check_segment(value: str, what: str, origin: object) -> str:
    """Reject anything that is not a single, plain path component."""
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or any(ord(char) < 32 for char in value)
    ):
        raise GeneratorError(f"{origin}: invalid {what} {value!r}")
    return value


def check_inside(cache_dir: Path, path: Path) -> Path:
    """Reject files that resolve outside the cache, for example through symlinks."""
    try:
        path.resolve().relative_to(cache_dir.resolve())
    except ValueError as exc:
        raise GeneratorError(f"{path}: resolves outside of {cache_dir}") from exc
    return path


def redact_url(parts: urllib.parse.SplitResult) -> str:
    return f"{parts.scheme}://{parts.hostname}{parts.path}"


def validate_url(url: str, origin: object, allow_http: bool) -> str:
    """Accept only plain https (optionally http) URLs without credentials."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError as exc:
        raise GeneratorError(f"{origin}: invalid URL {url!r}: {exc}") from exc
    schemes = ("https", "http") if allow_http else ("https",)
    if parts.scheme not in schemes:
        hint = " (use --allow-http)" if parts.scheme == "http" else ""
        raise GeneratorError(f"{origin}: not an https URL: {redact_url(parts)}{hint}")
    if not host:
        raise GeneratorError(f"{origin}: URL without a host: {url}")
    if parts.username is not None or parts.password is not None:
        raise GeneratorError(f"{origin}: URL contains credentials: {redact_url(parts)}")
    if parts.query or parts.fragment:
        raise GeneratorError(
            f"{origin}: URL contains a query or fragment: {redact_url(parts)}"
        )
    return url


def check_dest_prefix(value: str) -> str:
    prefix = value.rstrip("/")
    if not DEST_PREFIX.fullmatch(prefix) or any(
        segment in (".", "..") for segment in prefix.split("/")
    ):
        raise GeneratorError(
            f"invalid --dest-prefix {value!r}: use a relative path made of "
            "letters, digits and . _ + -"
        )
    return prefix


# Java properties files, as written by Ivy


def logical_lines(text: str) -> Iterator[str]:
    """Yield the logical lines of a properties file, joining continuations."""
    pending: str | None = None
    for raw in re.split(r"\r\n|\r|\n", text):
        line = raw.lstrip(" \t\f")
        if pending is not None:
            line = pending + line
            pending = None
        elif not line or line[0] in "#!":
            continue
        trailing = len(line) - len(line.rstrip("\\"))
        if trailing % 2 == 1:
            pending = line[:-1]
            continue
        yield line
    if pending is not None:
        yield pending


def unescape(raw: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(raw):
        char = raw[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        index += 1
        if index >= len(raw):
            break
        char = raw[index]
        if char == "u":
            digits = raw[index + 1 : index + 5]
            if len(digits) != 4 or any(d not in string.hexdigits for d in digits):
                raise GeneratorError(f"malformed unicode escape in {raw!r}")
            out.append(chr(int(digits, 16)))
            index += 5
        else:
            out.append(SIMPLE_ESCAPES.get(char, char))
            index += 1
    text = "".join(out)
    try:
        return text.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError as exc:
        raise GeneratorError(f"unpaired surrogate in {raw!r}") from exc


def parse_properties(text: str) -> dict[str, str]:
    """Parse the Java properties format: unicode escapes and continuation lines."""
    props: dict[str, str] = {}
    for line in logical_lines(text):
        index = 0
        while index < len(line):
            if line[index] == "\\":
                index += 2
                continue
            if line[index] in "=: \t\f":
                break
            index += 1
        rest = line[index:].lstrip(" \t\f")
        if rest[:1] in ("=", ":"):
            rest = rest[1:].lstrip(" \t\f")
        props[unescape(line[:index])] = unescape(rest)
    return props


# Ivy backend


def split_ivydata_name(path: Path) -> str:
    name = path.name
    prefix, suffix = "ivydata-", ".properties"
    if not (name.startswith(prefix) and name.endswith(suffix)):
        raise GeneratorError(f"{path}: not an ivydata file name")
    return name[len(prefix) : -len(suffix)]


def find_ivy_cached_file(module_dir: Path, file_name: str, version: str) -> Path | None:
    if file_name.endswith(".pom"):
        # Ivy stores the unmodified POM next to its converted ivy-<rev>.xml
        original = module_dir / f"ivy-{version}.xml.original"
        return original if original.is_file() else None
    matches = sorted(
        path
        for path in module_dir.rglob("*")
        if path.name == file_name and path.is_file()
    )
    if len({hash_file(path) for path in matches}) > 1:
        raise GeneratorError(
            f"{module_dir}: several different cached files named {file_name}"
        )
    return matches[0] if matches else None


def ivy_locations(data_file: Path, allow_http: bool) -> list[str]:
    """Remote URLs of the artifacts that an ivydata file records as existing."""
    try:
        props = parse_properties(read_text(data_file))
    except GeneratorError as exc:
        raise GeneratorError(f"{data_file}: {exc}") from exc
    prefixes = {
        key.rsplit(".", 1)[0] for key in props if key.endswith((".location", ".exists"))
    }
    locations: set[str] = set()
    for prefix in sorted(prefixes):
        exists = props.get(f"{prefix}.exists")
        location = props.get(f"{prefix}.location")
        if exists is None:
            raise GeneratorError(
                f"{data_file}: {prefix} has a location but no exists flag, "
                "unsupported ivydata format"
            )
        if exists == "false":
            continue
        if exists != "true":
            raise GeneratorError(
                f"{data_file}: unexpected value {exists!r} for {prefix}"
            )
        if not location:
            raise GeneratorError(f"{data_file}: no origin location for {prefix}")
        locations.add(
            validate_url(location, f"{data_file}: origin location", allow_http)
        )
    if not locations:
        raise GeneratorError(
            f"{data_file}: records no existing remote artifact, the cache is "
            "incomplete or uses a format this tool does not know"
        )
    return sorted(locations)


def ivy_artifacts(cache_dir: Path, allow_http: bool) -> list[Artifact]:
    artifacts: list[Artifact] = []
    data_files = sorted(cache_dir.rglob("ivydata-*.properties"))
    if not data_files:
        raise GeneratorError(f"{cache_dir}: no ivydata-*.properties files found")
    for data_file in data_files:
        version = check_segment(split_ivydata_name(data_file), "version", data_file)
        if is_snapshot(version):
            raise GeneratorError(f"{data_file}: SNAPSHOT version {version}")
        if IVY_DYNAMIC_REVISION.search(version):
            raise GeneratorError(
                f"{data_file}: dynamic revision {version}, pin the version and "
                "resolve again"
            )
        module_dir = data_file.parent
        module = check_segment(module_dir.name, "module", data_file)
        org = check_segment(module_dir.parent.name, "organisation", data_file)
        for url in ivy_locations(data_file, allow_http):
            file_name = check_segment(
                urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1], "file name", url
            )
            m2_path = f"{org.replace('.', '/')}/{module}/{version}/{file_name}"
            if not urllib.parse.urlsplit(url).path.endswith(f"/{m2_path}"):
                raise GeneratorError(
                    f"{data_file}: cannot derive a repository root from {url}, "
                    f"expected a path ending in /{m2_path}"
                )
            cached = find_ivy_cached_file(module_dir, file_name, version)
            if cached is None:
                raise GeneratorError(f"{data_file}: no cached file for {url}")
            artifacts.append(Artifact(url, m2_path, check_inside(cache_dir, cached)))
    return artifacts


# Maven backend


def parse_repo_args(values: list[str], allow_http: bool) -> dict[str, str]:
    repos: dict[str, str] = {}
    for value in values or [f"{DEFAULT_REPO[0]}={DEFAULT_REPO[1]}"]:
        repo_id, sep, url = value.partition("=")
        if not sep or not repo_id or not url:
            raise GeneratorError(f"invalid --repo {value!r}, expected ID=URL")
        repos[repo_id] = validate_url(url, f"--repo {repo_id}", allow_http).rstrip("/")
    return repos


def tracked_entries(tracking: Path) -> Iterator[tuple[str, str]]:
    """Yield (file name, repository id) for each entry of a _remote.repositories."""
    for number, line in enumerate(read_text(tracking).splitlines(), start=1):
        if not line.strip() or line.startswith("#"):
            continue
        entry, sep, _ = line.rpartition("=")
        file_name, sep2, repo_id = entry.rpartition(">")
        if not sep or not sep2:
            raise GeneratorError(f"{tracking}:{number}: malformed line {line!r}")
        yield check_segment(file_name, "file name", f"{tracking}:{number}"), repo_id


def untracked_files(cache_dir: Path, covered: set[Path]) -> list[Path]:
    """Files in the cache that no _remote.repositories entry accounts for."""
    found: list[Path] = []
    for path in sorted(cache_dir.rglob("*")):
        if not path.is_file() or path in covered:
            continue
        if path.name in M2_IGNORED_NAMES or path.name.endswith(M2_IGNORED_SUFFIXES):
            continue
        # Maven 3.9+ keeps resolver bookkeeping in .meta/ and similar hidden paths
        if any(part.startswith(".") for part in path.relative_to(cache_dir).parts):
            continue
        found.append(path)
    return found


def check_untracked(cache_dir: Path, covered: set[Path]) -> None:
    problems: list[str] = []
    for path in untracked_files(cache_dir, covered):
        if path.name.startswith("maven-metadata") and path.suffix == ".xml":
            warn(
                f"{path}: repository metadata is not recreated; builds that use "
                "version ranges, LATEST/RELEASE or plugin prefixes will fail offline"
            )
        else:
            problems.append(str(path))
    if problems:
        shown = problems[:MAX_LISTED_PROBLEMS]
        more = len(problems) - len(shown)
        suffix = f"\n... and {more} more" if more else ""
        raise GeneratorError(
            "files that no _remote.repositories entry accounts for, so they would "
            "be missing from the offline repository (installed locally, or the "
            "cache was not populated by Maven):\n" + "\n".join(shown) + suffix
        )


def m2_artifacts(cache_dir: Path, repos: dict[str, str]) -> list[Artifact]:
    artifacts: list[Artifact] = []
    covered: set[Path] = set()
    tracking_files = sorted(cache_dir.rglob("_remote.repositories"))
    if not tracking_files:
        raise GeneratorError(f"{cache_dir}: no _remote.repositories files found")
    for tracking in tracking_files:
        artifact_dir = tracking.parent
        rel_dir = artifact_dir.relative_to(cache_dir).as_posix()
        if is_snapshot(artifact_dir.name):
            raise GeneratorError(f"{tracking}: SNAPSHOT version {artifact_dir.name}")
        for file_name, repo_id in tracked_entries(tracking):
            if not repo_id:
                raise GeneratorError(
                    f"{tracking}: {file_name} has no repository id, it was "
                    "installed locally and cannot be fetched"
                )
            if repo_id not in repos:
                raise GeneratorError(
                    f"{tracking}: unknown repository id {repo_id!r} for {file_name} "
                    "(use --repo ID=URL)"
                )
            local_file = artifact_dir / file_name
            if not local_file.is_file():
                raise GeneratorError(f"{tracking}: {file_name} is listed but missing")
            m2_path = f"{rel_dir}/{file_name}"
            covered.add(local_file)
            artifacts.append(
                Artifact(
                    f"{repos[repo_id]}/{m2_path}",
                    m2_path,
                    check_inside(cache_dir, local_file),
                )
            )
    check_untracked(cache_dir, covered)
    return artifacts


# Output


def to_sources(artifacts: list[Artifact], dest_prefix: str) -> list[dict[str, str]]:
    by_dest: dict[str, Artifact] = {}
    for artifact in sorted(artifacts, key=lambda item: item.url):
        for segment in artifact.m2_path.split("/"):
            check_segment(segment, "path component", artifact.url)
        existing = by_dest.get(artifact.m2_path)
        if existing is None:
            by_dest[artifact.m2_path] = artifact
        elif existing.sha256 != artifact.sha256:
            raise GeneratorError(
                f"{artifact.url} and {existing.url} map to {artifact.m2_path} "
                "with different content"
            )
    sources: list[dict[str, str]] = []
    for artifact in sorted(by_dest.values(), key=lambda item: item.url):
        directory, _, file_name = artifact.m2_path.rpartition("/")
        sources.append(
            {
                "type": "file",
                "url": artifact.url,
                "sha256": artifact.sha256,
                "dest": f"{dest_prefix}/{directory}",
                "dest-filename": file_name,
            }
        )
    return sources


def ivy_settings(dest_prefix: str) -> str:
    root = quoteattr(f"file://${{ivy.settings.dir}}/{dest_prefix}")
    return (
        "<ivysettings>"
        '<settings defaultResolver="offline"/>'
        "<resolvers>"
        f'<ibiblio name="offline" m2compatible="true" root={root}/>'
        "</resolvers>"
        "</ivysettings>\n"
    )


def maven_settings(dest_prefix: str) -> str:
    repo = escape(f"${{user.dir}}/{dest_prefix}")
    return (
        '<settings xmlns="http://maven.apache.org/SETTINGS/1.0.0">\n'
        f"  <localRepository>{repo}</localRepository>\n"
        "  <offline>true</offline>\n"
        "</settings>\n"
    )


def write_files(files: list[tuple[Path, str]]) -> None:
    """Write all files or none: stage temporary files, then rename them."""
    staged: list[tuple[Path, Path]] = []
    try:
        for target, content in files:
            temp = target.with_name(f".{target.name}.tmp")
            temp.write_text(content, encoding="utf-8")
            staged.append((temp, target))
        for temp, target in staged:
            os.replace(temp, target)
    except OSError as exc:
        raise GeneratorError(f"cannot write the output: {exc}") from exc
    finally:
        for temp, _ in staged:
            temp.unlink(missing_ok=True)


# Verification


def retry_after(exc: urllib.error.HTTPError) -> float:
    value = (exc.headers.get("Retry-After") if exc.headers else None) or ""
    return min(float(value), MAX_RETRY_AFTER) if value.strip().isdigit() else 0.0


def fetch_sha256(url: str) -> str:
    request = urllib.request.Request(
        url, headers={"User-Agent": "flatpak-maven-generator"}
    )
    delay = 2.0
    problem = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = delay * random.uniform(0.75, 1.25)
        try:
            sha256 = hashlib.sha256()
            with urllib.request.urlopen(request, timeout=60) as response:
                for chunk in iter(lambda: response.read(65536), b""):
                    sha256.update(chunk)
            return sha256.hexdigest()
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_STATUS:
                raise GeneratorError(f"{url}: HTTP {exc.code}") from exc
            problem = f"HTTP {exc.code}"
            wait = max(wait, retry_after(exc))
        except (OSError, http.client.HTTPException) as exc:
            problem = str(exc) or type(exc).__name__
        if attempt < MAX_ATTEMPTS:
            time.sleep(wait)
            delay *= 2
    raise GeneratorError(f"{url}: {problem} (gave up after {MAX_ATTEMPTS} attempts)")


def verify_sources(sources: list[dict[str, str]]) -> None:
    def check(source: dict[str, str]) -> str | None:
        try:
            actual = fetch_sha256(source["url"])
        except GeneratorError as exc:
            return str(exc)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return f"{source['url']}: {exc}"
        if actual != source["sha256"]:
            return f"{source['url']}: sha256 mismatch, cached {source['sha256']}, remote {actual}"
        return None

    with ThreadPoolExecutor(max_workers=4) as pool:
        problems = [problem for problem in pool.map(check, sources) if problem]
    if problems:
        raise GeneratorError("verification failed:\n" + "\n".join(problems))


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = ArgParser(
        description="Generate flatpak-builder sources from a populated Ivy or "
        "Maven dependency cache."
    )
    parser.add_argument("--from", dest="backend", choices=["ivy", "m2"], required=True)
    parser.add_argument("cache_dir", metavar="CACHE_DIR", type=Path)
    parser.add_argument(
        "--repo",
        action="append",
        default=[],
        metavar="ID=URL",
        help="m2 only: map a repository id to its URL "
        "(default: central=https://repo.maven.apache.org/maven2)",
    )
    parser.add_argument("--dest-prefix", default="offline-repo")
    parser.add_argument(
        "--output", type=Path, default=Path("generated-maven-sources.json")
    )
    parser.add_argument("--emit-settings", type=Path, metavar="PATH")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument(
        "--allow-http",
        action="store_true",
        help="accept plain http repository URLs (https only by default)",
    )
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> None:
    if not args.cache_dir.is_dir():
        raise GeneratorError(f"{args.cache_dir}: not a directory")
    dest_prefix = check_dest_prefix(args.dest_prefix)
    if args.backend == "ivy":
        if args.repo:
            raise GeneratorError("--repo is only valid with --from m2")
        artifacts = ivy_artifacts(args.cache_dir, args.allow_http)
    else:
        repos = parse_repo_args(args.repo, args.allow_http)
        artifacts = m2_artifacts(args.cache_dir, repos)
    sources = to_sources(artifacts, dest_prefix)
    if args.verify:
        verify_sources(sources)
    files = [(args.output, json.dumps(sources, indent=4) + "\n")]
    if args.emit_settings:
        render = ivy_settings if args.backend == "ivy" else maven_settings
        files.append((args.emit_settings, render(dest_prefix)))
    write_files(files)
    print(f"wrote {len(sources)} sources to {args.output}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        run(args)
    except (GeneratorError, OSError, UnicodeDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
