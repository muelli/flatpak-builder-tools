# Flatpak Maven generator

Generates flatpak-builder `file` sources from a populated Apache Ivy or Maven
dependency cache. The sources recreate the cache as an offline repository in
standard Maven layout, so the build can run without network access.

Python 3.10 or newer, standard library only. Gradle is out of scope, see the
[Gradle generator](../gradle/README.md).

## How it works

1. Run your normal online build once, with a fresh cache directory.
2. Run the generator on that cache.
3. Commit the generated JSON and settings file, and include them in the manifest.

Every entry is `{"type": "file", "url", "sha256", "dest", "dest-filename"}`.
The checksum is taken from the cached file. Entries are sorted by URL and
deduplicated by destination path. If two URLs map to one path with identical
content, the lexicographically smallest URL is kept; different content is an
error. Running the tool twice on the same cache gives byte-identical output.

## Usage

```
./flatpak-maven-generator.py --from {ivy,m2} CACHE_DIR
    [--repo ID=URL ...] [--dest-prefix offline-repo]
    [--output generated-maven-sources.json] [--emit-settings PATH]
    [--verify] [--allow-http]
```

| Option | Meaning |
| --- | --- |
| `--from ivy` | `CACHE_DIR` is an Ivy cache (`<ivy home>/cache`), read through its `ivydata-*.properties` files. |
| `--from m2` | `CACHE_DIR` is a local Maven repository, read through `_remote.repositories`. |
| `--repo ID=URL` | m2 only. Maps a repository id to its URL. Repeatable. Default `central=https://repo.maven.apache.org/maven2`. An unknown id is an error. |
| `--dest-prefix` | Directory inside the build directory. Default `offline-repo`. A relative path of letters, digits and `. _ + -`; anything else is an error. |
| `--emit-settings` | Ivy: an ivysettings file. Maven: a `settings.xml`. Both point at the prefix. |
| `--verify` | Downloads every URL and compares the sha256 with the cached file. Retries timeouts, dropped connections and HTTP 408, 429 and 5xx with backoff and honours `Retry-After`. Reports every problem, and writes no output if there is one. |
| `--allow-http` | Accept `http://` repository URLs. Only `https://` is accepted by default. URLs with credentials, a query or a fragment are always an error. |

Exit code 0 on success, 1 on any error. Errors name the offending file or URL.
The output files are written together or not at all.

### Ant and Ivy

```
ant -Divy.default.ivy.user.dir=$PWD/ivy-home resolve   # or your normal target
flatpak-maven-generator.py --from ivy ivy-home/cache --verify \
    --emit-settings ivysettings-offline.xml
```

Use a fresh Ivy home, otherwise unrelated artifacts end up in the sources.
The Ivy cache keeps the original POM of each module as `ivy-<rev>.xml.original`;
that file is what is hashed for the POM URL. The repository root is derived from
each URL, which must end in `group/path/artifact/version/file`; otherwise the
generator exits with an error naming the URL.

The emitted ivysettings replaces the whole file. If your `ivysettings.xml`
defines properties or several resolvers, merge the emitted `<resolver>` into it
instead of copying the emitted file over it. The resolver root is
`file://${ivy.settings.dir}/<prefix>`, so the settings must be loaded from a
file, not from a URL, and the prefix is relative to the directory of that file.

An `ivydata` file that records no existing remote artifact, a dynamic revision
(`latest.release`, `1.+`, `[1.0,2.0)`) and a SNAPSHOT version are errors, since
each would silently produce an incomplete repository. Pin the version and
resolve again.

### Maven

```
mvn -Dmaven.repo.local=$PWD/m2 package
flatpak-maven-generator.py --from m2 m2 --verify --emit-settings settings.xml
```

Add one `--repo ID=URL` per repository id that appears in the cache. Files that
Maven resolved from a local install (empty repository id) are an error.

Only files that a `_remote.repositories` entry lists are included. The files
`*.lastUpdated`, `resolver-status.properties`, `_remote.repositories`, the
checksum files and anything under a hidden directory such as `.meta` are
bookkeeping and ignored. Any other file in the cache that no entry accounts for
is an error, because it would be missing from the offline repository. The one
exception is `maven-metadata-*.xml`: it is not recreated and produces a warning,
since builds that use version ranges, `LATEST`/`RELEASE` or plugin prefixes need
it and will fail offline.

The emitted `settings.xml` sets `<localRepository>${user.dir}/<prefix>` and
`<offline>true`. `${user.dir}` is the directory Maven is started from, so run it
from the directory that contains the prefix. If a build step changes directory,
pass `-Dmaven.repo.local=$PWD/<prefix> -o` instead of relying on the settings
file. Maven also writes into this directory during the build, since it is the
local repository.

### Manifest snippet

```yaml
modules:
  - name: myapp
    buildsystem: simple
    build-commands:
      - mvn -o -s settings.xml package        # Maven
      # - cp ivysettings-offline.xml ivysettings.xml && ant dist   # Ivy
    sources:
      - generated-maven-sources.json
      - settings.xml
```

## Limitations

- Gradle is not supported.
- SNAPSHOT versions are always refused. The cache holds `-SNAPSHOT` file names
  but the repository only has timestamped ones, so the URLs cannot be derived.
- Dynamic versions are not supported, see the Ivy and Maven sections.
- Only artifacts that were actually resolved are included. Resolve every
  configuration or profile that the offline build needs.
- The cache must have been produced with the same JDK and tool versions as the
  offline build, since plugin and compiler dependencies can depend on them.
- Repository URLs must be `https` (`http` with `--allow-http`). Ivy locations
  that are anything else, for example `file:`, are an error.
- The offline repository lives inside the build directory, so build steps that
  scan the source tree can see it. Apache RAT (`rat-check`) failed on it in the
  commons-cli validation; pass `-Drat.skip=true` or an equivalent flag.
- `--verify` needs network access and can be slow on large caches.

## Development

```
uv sync
uv run ruff format --check
uv run ruff check
uv run mypy .
uv run pytest
```
