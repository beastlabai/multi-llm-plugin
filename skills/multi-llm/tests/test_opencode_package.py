"""The ``opencode-multi-llm`` npm package: its build, its manifest, its plugin.

**Why these rows read the way they do.** The plugin is JavaScript and the single
owners it must not drift from are Python, so almost every assertion here grades
the JS *against a Python owner* rather than against an expectation someone typed.
Two rows carry the weight of that: ``test_worker_flags_are_reserved``, an
equivalence with ``cli_common.flag_present()`` over a shared case table, and
``test_every_uv_candidate_spelling_agrees_with_the_source``, which lives in its
own module. Where a rule has no Python owner to mirror — the argv order, the
zero-element empty positional, the reserved ``--interactive`` — the row carries
the expected argv as a literal, which is what moves that half of the
specification out of a plan document and into the repository.

**Where each row's input comes from.** ``.gitignore`` deletes the obvious answer:
``packaging/opencode/{dist/,skills/,*.tgz}`` are build artifacts, and CI never
runs ``build.py``. So on a clean checkout **no build artifact exists**, and a row
that reads one is red before it asserts anything. Three classes:

* **(src)** — the default, and preferred wherever there is a choice. Reads
  ``packaging/opencode/src/index.mjs``, never ``dist/index.mjs``, and renders what
  it needs in-process. It also removes an ambiguity from every red row: a failure
  can never mean "someone forgot to rebuild".
* **(build)** — genuinely needs ``build.py``'s output. A **session-scoped**
  fixture builds into a temp directory and yields it; it never writes into the
  working tree, so a developer's stale ``dist/`` can neither hide a failure nor
  cause one. Needs uv and Python only, no npm, so it runs on all three OS legs.
* **(pack, Linux)** — needs ``npm pack``. These belong to the Linux-only package
  job and nowhere else; in the default suite they skip with a named reason.

Because the build emits ``dist/index.mjs`` as a **verbatim copy** of
``src/index.mjs``, a (src) grep is a grep against what ships —
``test_dist_mirrors_src`` is what pins that equivalence rather than leaving it
assumed.
"""

from __future__ import annotations

import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

SKILL_ROOT = Path(__file__).parent.parent
REPO_ROOT = SKILL_ROOT.parent.parent
PACKAGE_DIR = REPO_ROOT / "packaging" / "opencode"
SRC_MJS = PACKAGE_DIR / "src" / "index.mjs"
MANIFEST = PACKAGE_DIR / "package.json"

sys.path.insert(0, str(SKILL_ROOT))
sys.path.insert(0, str(REPO_ROOT / "packaging"))

import modes as mode_table  # noqa: E402
from utils import (  # noqa: E402
    cli_common,
    host_capabilities as caps,
    host_install,
    progress_tracker,
    provider_registry,
    run_status,
    unattended,
)

sys.path.insert(0, str(PACKAGE_DIR))
import build as pkg_build  # noqa: E402
from common import payload  # noqa: E402
from tests.generated_distributions import DISTRIBUTIONS  # noqa: E402
from tests.source_cache import source_tree  # noqa: E402


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------

#: Set by the PR package job. When it is set, a row that would skip **fails**
#: instead: a gate that skips silently everywhere is indistinguishable from a
#: gate that passes.
REQUIRE_ROWS_ENV = "MLLM_REQUIRE_PACKAGE_ROWS"


def _unavailable(reason: str) -> None:
    """Skip, or fail if the package job demanded this row actually run."""
    if os.environ.get(REQUIRE_ROWS_ENV):
        pytest.fail(f"{REQUIRE_ROWS_ENV} is set but this row cannot run: {reason}")
    pytest.skip(reason)


def _generated_version_problem(tree, root: Path, owner: str):
    """Why *tree*'s generated manifest under *root* is off the version chain, or ``None``.

    Every failure names the command that fixes it. The file is generated, so editing
    it by hand is the wrong fix and the next build would overwrite it anyway.
    """
    manifest = root / tree.root / tree.version_manifest
    if not manifest.is_file():
        return f"{manifest} is missing; run `{tree.regen}`."
    try:
        version = json.loads(manifest.read_text(encoding="utf-8")).get("version")
    except ValueError as exc:
        return f"{manifest} does not parse ({exc}); run `{tree.regen}`."
    if version != owner:
        return (
            f"{tree.root}{tree.version_manifest} says {version}, pyproject.toml says "
            f"{owner}. It is generated: run `{tree.regen}`."
        )
    return None


def _need_node() -> str:
    node = shutil.which("node")
    if not node:
        _unavailable("node is not on PATH; the plugin is JavaScript")
    return node


def _load_bump():
    """``packaging/opencode/bump.py`` by path, as ``test_opencode_version_pins``
    loads it: a bare ``import bump`` would bind whatever module of that name
    another test put on ``sys.path`` first."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "opencode_bump_for_package_tests", PACKAGE_DIR / "bump.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


#: One release in the schema's spelling: ``x.y.z`` plus an optional
#: pre-release or build suffix. Dot-separated identifiers only, so a trailing
#: ``.tgz`` or a sentence's full stop is never read as part of the version.
_RELEASE = r"[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z]+(?:[.-][0-9A-Za-z]+)*)?"


def _package_versions(text: str, name: str, *, tarballs: bool = False) -> set:
    """Every version of package *name* that *text* spells as ``name@<v>``.

    With *tarballs*, ``name-<v>.tgz`` counts too: on the npm README a tarball
    name is a version a bump has to find, like a spec. The pages a user installs
    from spell no tarball, so they ask for specs alone.
    """
    separators = "[@-]" if tarballs else "@"
    return set(re.findall(rf"{re.escape(name)}{separators}({_RELEASE})", text))


@pytest.fixture(scope="session")
def built_package(tmp_path_factory) -> Path:
    """``build.py``'s output, in a temp directory. Never the working tree."""
    destination = tmp_path_factory.mktemp("opencode-package")
    pkg_build.build(destination=destination, allow_dirty=True)
    return destination


def module_url(package: Path) -> str:
    """The built plugin as a ``file:`` URL, which is what ``import()`` takes.

    Node's ESM loader reads a bare string as a URL, and ``C:\\...`` parses as
    the scheme ``c:`` (``ERR_UNSUPPORTED_ESM_URL_SCHEME``). POSIX paths happen
    to be valid specifiers, which is the only reason ``str(path)`` ever worked.
    Only the specifier needs this: a path handed to ``fs`` or ``process.env``
    inside the snippet is an ordinary string.
    """
    return (package / "dist" / "index.mjs").as_uri()


def run_node(script: str, *, cwd: Path | None = None, env: dict | None = None):
    """Evaluate an ES-module snippet and return its ``CompletedProcess``."""
    node = _need_node()
    environment = dict(os.environ)
    if env:
        environment.update(env)
    return subprocess.run(
        [node, "--input-type=module", "-e", textwrap.dedent(script)],
        cwd=str(cwd) if cwd else None,
        env=environment,
        capture_output=True,
        # UTF-8 both ways: Node writes it, and `text=True` alone decodes with the
        # locale (cp1252 on Windows), which turns every em dash in a result into
        # three characters nothing compares equal to.
        encoding="utf-8",
        timeout=300,
    )


#: What the snippets below stand on. ``calling`` is the call ``execute`` runs on
#: (``callFrom``'s shape), for a session in one directory whose permission is
#: granted; ``opencode`` is a plugin context of 2.x's shapes, recording what the
#: plugin registers and submits, with ``over`` replacing whole domains.
HARNESS_JS = """
    const calling = (directory, extra = {}) => ({
      facts: async () => ({ anchor: directory, model: null }),
      authorize: async () => {},
      ...extra,
    })
    const opencode = (over = {}) => {
      const seen = { tools: [], commands: [], prompts: [], asserted: [], listed: null }
      let wake = null
      const ctx = {
        location: {
          directory: process.cwd(),
          project: { id: "p", directory: process.cwd(), canonical: process.cwd() },
        },
        tool: { transform: async (edit) => { edit({ add: (t) => seen.tools.push(t) }) } },
        command: {
          transform: async (edit) => { edit({ add: (c) => seen.commands.push(c) }) },
          list: async () => ({ location: {}, data: seen.listed ?? seen.commands }),
        },
        session: {
          get: async ({ sessionID }) => ({ id: sessionID, location: {} }),
          context: async () => [],
          prompt: async (input) => { seen.prompts.push(input) },
        },
        permission: { assert: async (input) => { seen.asserted.push(input) } },
        event: {
          subscribe: ({ signal }) => (async function* () {
            while (!signal.aborted) {
              await new Promise((resolve) => {
                wake = resolve
                signal.addEventListener("abort", resolve, { once: true })
              })
              if (!signal.aborted) yield { type: "command.updated" }
            }
          })(),
        },
        ...over,
      }
      // The registry changed: hand the plugin one event and let it look.
      const updated = async () => {
        wake?.()
        await new Promise((resolve) => setTimeout(resolve, 20))
      }
      return { ctx, seen, updated }
    }
    const toolContext = (extra = {}) => ({
      sessionID: "ses_1", agent: "build", messageID: "msg_1", id: "call_1",
      signal: new AbortController().signal, progress: async () => {}, ...extra,
    })
"""


def node_json(script: str, package: Path, **kwargs):
    """Import the built plugin, run *script*, and parse its printed JSON.

    The snippet gets ``plugin`` (the module's default export), ``T`` (its test
    hooks), ``surface`` (the generated CLI surface) and :data:`HARNESS_JS`.

    ``plugin.execute`` and ``T`` hang on the exported object beside ``id`` and
    ``setup``. The loader reads those two and ignores the rest (measured on
    2.6.7), so the suite reaches them without a second export.
    """
    prelude = f"""
    const {{ default: plugin }} = await import({json.dumps(module_url(package))})
    const T = plugin.__testing
    const surface = T.loadSurface()
    const emit = (value) => console.log("@@" + JSON.stringify(value) + "@@")
    """ + HARNESS_JS
    result = run_node(prelude + textwrap.dedent(script), **kwargs)
    assert result.returncode == 0, result.stdout + result.stderr
    match = re.search(r"@@(.*)@@", result.stdout, re.S)
    assert match, f"snippet printed no payload:\n{result.stdout}\n{result.stderr}"
    return json.loads(match.group(1))


# ===========================================================================
# The manifest and the package shape
# ===========================================================================

class TestManifest:
    def test_package_declares_no_dependencies(self):
        """``dependencies`` and ``peerDependencies`` both absent or empty.

        Zero-dep is what makes local-tarball testing and a cheap real install
        both work: the loader never reads ``dependencies``, so a *pre-extracted*
        package with declared deps loads fine — but a ``file:``/tarball install
        of a dependency-declaring package fails, because npm must then fetch.

        The peer half is not a formality. npm 7+ auto-installs peers, so a
        ``peerDependencies`` entry costs exactly what a ``dependencies`` one
        does: measured, an 11 KB package declaring one peer produced a **63 MB**
        spec directory. That cost lands per pinned version and is never
        reclaimed. Worse for correctness, a peer range resolves independently of
        the running binary, so it does not even buy version agreement with the
        host.
        """
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        assert not manifest.get("dependencies")
        assert not manifest.get("peerDependencies")

    def test_the_plugin_sdk_types_are_the_host_pin(self):
        """``devDependencies["@opencode/plugin"]`` is the supported host
        release, exactly, and ``make opencode-bump`` is what moves it.

        The development checkJs gate checks against it: ``src/index.mjs`` is JavaScript the
        build copies verbatim, and consumers never install devDependencies. It
        is the reference for the plugin API the source's comments rely on. But
        ``package.json`` ships in the tarball, so a stale value publishes a
        plugin API version older than the ``engines`` floor beside it. That is
        how this row was found: 1.18.23 under a 1.19.3 floor, behind a row that
        only checked the entry existed. OpenCode publishes the SDK at every host
        version, so the host pin owns it: a :data:`bump.PINS` site, which
        ``test_every_pin_agrees`` then holds equal to every other pin.
        """
        from utils.providers.opencode import OpenCodeProvider

        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        pinned = manifest.get("devDependencies", {}).get("@opencode/plugin")
        # Exact, never a range: a range resolves independently of the host it
        # describes, which is the drift this row exists to stop.
        assert pinned == OpenCodeProvider.verified_version, (
            f"@opencode/plugin is {pinned!r}, the host pin is "
            f"{OpenCodeProvider.verified_version}; move both with "
            "`make opencode-bump VERSION=<x.y.z>`"
        )
        bump = _load_bump()
        sites = [
            name for name, rel, pattern in bump.PINS
            if rel == MANIFEST.relative_to(REPO_ROOT) and "@opencode/plugin" in pattern
        ]
        assert len(sites) == 1, (
            "the SDK pin is not one bump.PINS site, so `make opencode-bump` "
            f"would leave it behind (sites naming it: {sites})"
        )
        assert bump.read_pins(REPO_ROOT)[sites[0]] == pinned

    def test_package_manifest_is_publishable(self):
        """The publishable shape, asserted rather than remembered."""
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        for key in ("description", "keywords", "repository", "license", "files"):
            assert manifest.get(key), f"manifest is missing {key!r}"
        # The discovery mechanism: opencode users find plugins by this keyword.
        assert manifest["keywords"][0] == "opencode-plugin"
        assert manifest["type"] == "module"
        # `files` must name both, explicitly. With no `files` key the
        # package-root .gitignore becomes the ignore list; with `files: ["dist"]`
        # the skill tree vanishes silently.
        assert "dist" in manifest["files"] and "skills" in manifest["files"]
        assert "README.md" in manifest["files"] and "LICENSE" in manifest["files"]

        # Resolution tries exports["./server"] FIRST, then main, and never
        # exports["."]. Both of the first two must point at the built copy.
        assert manifest["main"] == "./dist/index.mjs"
        assert manifest["exports"]["./server"] == "./dist/index.mjs"

    def test_the_build_hook_is_prepack(self):
        """``prepack``, never ``prepublishOnly`` — and the difference is the
        entire reason for having a hook.

        ``prepublishOnly`` fires on ``npm publish`` and **nowhere else**;
        ``npm pack`` does not run it. ``npm pack`` is exactly what
        ``make opencode-package`` and the pre-publish gate invoke, so a build
        wired only to ``prepublishOnly`` leaves every pack path free to ship
        whatever ``dist/`` happens to be lying around.

        Not ``prepare`` either: ``prepare`` is a strict superset that also runs
        on a bare ``npm install``/``npm ci`` inside the package directory,
        neither of which has any business shelling out to uv.
        """
        scripts = json.loads(MANIFEST.read_text(encoding="utf-8")).get("scripts", {})
        assert "prepack" in scripts, "the build hook must be prepack"
        assert "prepublishOnly" not in scripts
        assert "prepare" not in scripts
        # It must invoke the build, never a nested `npm pack`: npm packs by
        # itself immediately after the hook, so a hook that packs writes a .tgz
        # nobody publishes and packs twice on the make path.
        assert "build.py" in scripts["prepack"]
        assert "npm" not in scripts["prepack"]

    def test_the_package_readme_pins_the_same_version(self):
        """The npm landing page's spec agrees with the manifest.

        It is hand-written prose carrying a version number, which is exactly the
        drift the one-owner chain exists to prevent everywhere else — and it is
        the page a user copies the install line from, so a stale number here is a
        config entry that resolves to nothing.
        """
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        readme = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
        spec = f"{manifest['name']}@{manifest['version']}"
        assert spec in readme, f"the package README does not pin {spec}"
        # And it names no OTHER version of itself — not as a spec, and not as a
        # tarball name either, which is spelled `<name>-<version>.tgz` and is
        # written `<version>` in the prose for exactly this reason: every
        # number left in the page is one a version bump has to find, and this
        # is what finds it. It pins `version`, never `public_version`: it ships
        # inside that version and is read only once npm has it.
        stale = _package_versions(readme, manifest["name"], tarballs=True) - {
            manifest["version"]
        }
        assert not stale, f"the package README also names {sorted(stale)}"

        floor = re.search(
            r">=\s*([0-9]+\.[0-9]+\.[0-9]+)", manifest["engines"]["opencode"]
        ).group(1)
        assert floor in readme, (
            f"the README does not state the {floor} floor `engines` enforces"
        )

    def test_the_package_readme_reads_as_published(self):
        """The npm README is read only on npm, from inside the published version.

        npm takes it with the tarball, and editing GitHub afterwards does not
        change the bytes already published. So it must never say the package is
        unavailable. It must still carry what a first install needs: the
        local-directory route, the first-run network requirement (with the uv
        flags the plugin really passes, read from their owner), and the support
        claim. That claim is Linux. Windows and macOS keep their caveat, because
        mocked suites passing on those OSes are not an OpenCode install there.
        """
        readme = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
        flat = " ".join(readme.split())
        for unavailable in ("not yet published", "before this package is published",
                            "unpublished", "resolves to nothing"):
            assert unavailable not in flat.lower(), (
                f"the npm README says {unavailable!r}, and npm only ever shows it "
                "for a published version"
            )
        assert '{ "plugins": ["/abs/path/to/packaging/opencode"] }' in readme
        flags = " ".join(unattended.DEFAULT_UV_RUN_ARGS)
        assert f"`uv run {flags}`" in flat, (
            f"the first-run section no longer names `uv run {flags}`"
        )
        assert "needs network" in flat
        assert "Supported on **Linux**." in flat
        assert "**Windows is untested on this route.**" in flat
        assert "macOS is in the same position." in flat

    #: The last plugin version made for OpenCode 1.x.
    LAST_1X = "0.1.17"

    def test_the_package_readme_says_whether_npm_has_a_version_for_opencode_2(self):
        """The page ships inside the package, so what it says about npm has to be
        true of the version it ships in: there is none for OpenCode 2 while the
        tree still carries the last 1.x number, and the first number after it is
        that first version."""
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        page = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
        flat = " ".join(page.split())
        notice = "**No version for OpenCode 2 is on npm yet.**"
        lead = "From the first release for OpenCode 2 on, add the plugin to your OpenCode config"
        if manifest["version"] == self.LAST_1X:
            assert notice in flat and lead in flat, (
                f"{self.LAST_1X} on npm is the plugin for OpenCode 1.x, so while the "
                "package carries that number its README must say that no version for "
                "OpenCode 2 is on npm yet"
            )
            return
        assert "on npm yet" not in flat and "From the first release" not in flat, (
            f"version {manifest['version']} is a release for OpenCode 2, and "
            "packaging/opencode/README.md ships inside it. Under \"## Install\", "
            f"delete the whole paragraph that starts with {notice!r}, and reword "
            f"the start of the next one, {lead!r}, to \"Add the plugin to your "
            'OpenCode config".'
        )
        assert "Add the plugin to your OpenCode config" in flat

    def test_the_package_readme_paragraphs_fit_the_page(self):
        """Prose only: a table, a code block or a list entry may be wider."""
        page = (PACKAGE_DIR / "README.md").read_text(encoding="utf-8")
        prose = re.sub(r"^```.*?^```", "", page, flags=re.S | re.M)
        wide = [line for line in prose.splitlines()
                if len(line) > 82 and not line.startswith(("|", "- ", "#"))]
        assert wide == []

    def test_engines_floor_matches_the_container_pin(self):
        """A4 item 6: the ``engines`` floor is the one supported release.

        This is the one field in the manifest whose correct value lives in
        *other* files, so it is the field most likely to go stale while still
        looking deliberate. Since 2026-10-02 the floor is the one supported
        opencode release — the container's own pin, the parser-fixture pin and
        the adapter's ``min_version`` at once (``make opencode-bump`` moves all
        of them; ``test_opencode_version_pins.py`` holds them equal).

        Second half of the same row: the floor must sit **at or above** the
        parser-fixture pin, so the package's declared floor does not disagree
        with the second, undeclared floor. OpenCode 2 does not enforce
        ``engines`` (measured on 2.6.7), so the field informs and gates nothing.
        """
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        spec = manifest["engines"]["opencode"]
        floor = re.search(r">=\s*([0-9]+\.[0-9]+\.[0-9]+)", spec)
        assert floor, f"no floor in engines.opencode: {spec!r}"
        # The ceiling is at the major only, where the plugin API may change.
        assert "<3.0.0" in spec, f"the ceiling must be <3.0.0, got {spec!r}"

        container = json.loads(
            (SKILL_ROOT / "tests" / "container" / "package.json").read_text("utf-8")
        )
        pinned = container["dependencies"]["@opencode/cli"].lstrip("^~=")
        assert _version(floor.group(1)) <= _version(pinned), (
            f"engines floor {floor.group(1)} is above the container's "
            f"@opencode/cli pin {pinned}; the container could never load the "
            "package it is supposed to grade"
        )

        fixture_pin = _parser_fixture_version()
        assert _version(floor.group(1)) >= _version(fixture_pin), (
            f"engines floor {floor.group(1)} sits *below* the parser-fixture pin "
            f"{fixture_pin}, so the package would admit versions the shipped "
            "stream fixtures were never captured from"
        )

    def test_engines_floor_is_the_container_pin(self):
        """Row 6 exactly: the floor **equals** the container's opencode pin.

        The row above holds the floor at or below the pin and at or above the
        parser-fixture pin; under the support policy (the newest release is the
        only supported one) those collapse to one release, and this is the
        equality the gate grades. The whole spec is matched, so a ceiling other
        than ``<3.0.0`` or a second clause fails too.
        """
        spec = json.loads(MANIFEST.read_text(encoding="utf-8"))["engines"]["opencode"]
        match = re.fullmatch(r">=([0-9]+\.[0-9]+\.[0-9]+) <3\.0\.0", spec)
        assert match, f"engines.opencode is {spec!r}, not `>=<pin> <3.0.0`"
        container = json.loads(
            (SKILL_ROOT / "tests" / "container" / "package.json").read_text("utf-8")
        )
        pinned = container["dependencies"]["@opencode/cli"]
        assert match.group(1) == pinned, (
            f"engines floor {match.group(1)} is not the container's @opencode/cli pin "
            f"{pinned}; `make opencode-bump` moves both"
        )


def _version(text: str):
    return tuple(int(part) for part in text.split(".")[:3])


def _parser_fixture_version() -> str:
    source = (SKILL_ROOT / "utils" / "providers" / "opencode.py").read_text("utf-8")
    match = re.search(r'verified_version\s*[:=]\s*["\']([0-9.]+)["\']', source)
    assert match, "no verified_version found in utils/providers/opencode.py"
    return match.group(1)


# ===========================================================================
# The JS, graded as text (src)
# ===========================================================================

class TestJavaScriptSource:
    def test_no_bare_specifiers_in_js(self):
        """Every runtime ``import`` is a ``node:`` builtin.

        This is the rule that decides whether the plugin loads at all. A runtime
        import that cannot resolve next to the plugin fails **completely
        silently** — exit 0, the plugin still listed in ``plugin[]``, config
        unmutated, and a 0-byte debug log. It, not the ``dependencies`` field, is
        what kills a plugin offline.
        """
        text = SRC_MJS.read_text(encoding="utf-8")
        specifiers = re.findall(r'^\s*import\s[^"\']*["\']([^"\']+)["\']', text, re.M)
        specifiers += re.findall(r'^\s*import\s+["\']([^"\']+)["\']', text, re.M)
        assert specifiers, "no imports found — the grep is broken, not the file"
        for specifier in specifiers:
            assert specifier.startswith("node:"), (
                f"bare specifier {specifier!r}: a runtime import that cannot "
                "resolve next to the plugin kills it silently at exit 0"
            )

    def test_skill_dir_is_composed_with_node_path(self):
        """Every derived path is built with ``path.join``/``path.resolve``.

        A plain grep — no node, no npm, nothing built — so it is collected on the
        macOS and Windows legs plain CI already runs, and it is the only
        Windows-relevant assertion the suite has.

        Read what it does *not* buy: spelling, not behaviour. Green on the
        Windows leg says the JS builds a backslash-separated skill dir there, not
        that the path survives ``--project``, ``uv run`` and the Python side.
        """
        text = SRC_MJS.read_text(encoding="utf-8")
        assert "import.meta.dirname" in text
        # No path expression concatenates a "/" literal onto a derived path.
        offenders = [
            line.strip()
            for line in text.splitlines()
            if re.search(r'(SKILL_DIR|PACKAGE_DIR|DIST_DIR)\s*\+\s*["\']/', line)
            or re.search(r'["\']/["\']\s*\+\s*(SKILL_DIR|PACKAGE_DIR|DIST_DIR)', line)
        ]
        assert not offenders, "string-concatenated paths:\n" + "\n".join(offenders)
        for anchor in ("PACKAGE_DIR", "SKILL_DIR", "DIST_DIR"):
            assignment = re.search(rf"const {anchor} = (.+)", text)
            assert assignment, f"{anchor} is not defined"
            assert "path.join" in assignment.group(1) or "path.resolve" in (
                assignment.group(1)
            ), f"{anchor} is not composed with node:path: {assignment.group(1)}"

    def test_no_core_prose_in_js(self):
        """No mode word, no alias, no summary, no sentence from the core.

        The JS analogue of the shim rule. The tool's description and arg-schema
        descriptions are assembled at load from ``dist/cli-surface.json``, so the
        file's only added text is the connective scaffold around generated
        values.
        """
        text = SRC_MJS.read_text(encoding="utf-8")
        body = _code_only(text)

        for mode in mode_table.user_facing_modes():
            assert f'"{mode.name}"' not in body, (
                f"mode word {mode.name!r} is a literal in the JS; it must come "
                "from cli-surface.json"
            )
            assert mode.summary not in text, (
                f"{mode.name}'s summary is duplicated into the JS"
            )
        # One genuine collision to exclude, and it is worth naming rather than
        # loosening the rule for: the alias `abort` is also the DOM event name
        # on an AbortSignal, which the cancellation contract necessarily
        # listens for. Strip those calls, then the scan is exact again.
        listeners = re.sub(
            r"(add|remove)EventListener\??\.?\([^)]*\)", "", body
        )
        for alias in mode_table.ALIASES:
            # `abort`/`cancel`/`stop`/`review`/`tasks` — never spelled here.
            assert f'"{alias}"' not in listeners, (
                f"alias {alias!r} is a JS literal"
            )

        # No sentence from the instruction core.
        for path in sorted((SKILL_ROOT / "instructions").glob("*.md")):
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if len(stripped) < 60 or stripped.startswith(("#", "-", "*", "`")):
                    continue
                assert stripped not in text, (
                    f"a sentence from {path.name} is duplicated into the JS"
                )

        # No needs-human prose, no outcomes line, no lede — the surface's own
        # authored strings. The three scans above walk closed sets (mode words,
        # aliases, core sentences) that a `modes.py` string constant is in none
        # of, which is how the exit-3 message sat in this file as a bare literal
        # for as long as it did. Scanned by *fragment* after joining the file's
        # `" + "`-concatenated literals: a JS string is wrapped across lines,
        # so a whole-sentence absence check would match nothing and pass
        # vacuously.
        surface = pkg_build.cli_surface()
        authored = [
            *surface["needs_human_message"].values(),
            surface["outcomes_line"],
            surface["needs_human_option"],
            mode_table.TOOL_DESCRIPTION_LEDE,
            # Schema v4: the argument descriptions and the description's
            # connective text are the emitter's, never this file's.
            *surface["argument_descriptions"].values(),
            surface["tool_description"],
        ]
        joined = _joined_literals(body)
        for clause in authored:
            for fragment in _prose_fragments(clause):
                assert fragment not in joined, (
                    f"needs-human/description prose is a literal in the JS "
                    f"({fragment!r}); it must be read from cli-surface.json"
                )

    def test_no_flag_name_is_a_js_literal(self):
        """The reserved and baked flags come from the generated table.

        The set is closed by construction — it is exactly the flags the plugin
        composes — and that closure only holds if both sides read one owner.
        """
        body = _code_only(SRC_MJS.read_text(encoding="utf-8"))
        for flag in (
            "--host", "--yes", "--exec-subagents", "--detach", "--non-interactive",
            "--if-not-running", "--max-detached", "--interactive", "--internal-",
            "--frozen", "--no-dev",
        ):
            assert f'"{flag}"' not in body, (
                f"{flag!r} is a literal in the JS; it must be read from "
                "cli-surface.json, whose owner is Python"
            )


def _code_only(text: str) -> str:
    """*text* with block and line comments removed.

    The prose rules are about what the plugin *shows a model*, not about what a
    maintainer reads: this file's own comments necessarily name the flags and
    modes they explain.
    """
    without_block = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    return "\n".join(
        line for line in without_block.splitlines()
        if not line.strip().startswith("//")
    )


def _joined_literals(code: str) -> str:
    """*code* with adjacent ``"a" + "b"`` string literals joined into one.

    A long JS string is spelled as fragments concatenated across lines, so an
    absence assertion on a whole sentence would never see it. Collapsing the
    ``" +\\n  "`` seams (and the whitespace around them) makes a wrapped literal
    read as the one string a model receives.
    """
    return re.sub(r'"\s*\+\s*"', "", code)


def _prose_fragments(clause: str, minimum: int = 24) -> list:
    """The sentence-sized pieces of an authored clause, tokens stripped.

    Split at sentence *and* clause boundaries (commas included) so a reworded
    sentence in the JS is still caught by the clauses it kept, while the
    ``{phase}``/``{error}`` tokens — which the JS legitimately spells when it
    substitutes them — never become a fragment of their own.
    """
    stripped = re.sub(r"\{(?:phase|error)\}", " ", clause)
    pieces = re.split(r"(?<=[.;:,])\s+", stripped)
    return [
        piece.strip() for piece in pieces if len(piece.strip()) >= minimum
    ]


# ===========================================================================
# The build's artifacts (build)
# ===========================================================================

class TestBuildArtifacts:
    def test_dist_mirrors_src(self, built_package):
        """``dist/index.mjs`` is byte-identical to ``src/index.mjs``.

        One assertion, and it is what licenses every (src) grep above to stand in
        for the shipped file. If the build ever acquires a transform, this row
        goes red first and the greps move rather than quietly grading the wrong
        bytes.
        """
        assert (built_package / "dist" / "index.mjs").read_bytes() == (
            SRC_MJS.read_bytes()
        )

    def test_the_module_is_one_plugin_definition(self, built_package):
        """The built module's one export is a ``default`` with ``id`` and ``setup``.

        MEASURED on 2.6.7: the loader reads ``default`` and refuses a module
        without an ``id`` and a ``setup`` there with one WARN in OpenCode's own
        log file, exit 0 and no tool offered. A property it does not know and a
        second named export are ignored, neither read nor called, which is why
        ``execute`` and ``__testing`` may sit beside the two.

        It grades the **built** ``dist/index.mjs``, because what OpenCode loads
        is whatever ``exports`` resolve to.
        """
        result = run_node(
            f"""
            const module = await import({json.dumps(module_url(built_package))})
            const one = module.default
            console.log("@@" + JSON.stringify({{
              exports: Object.keys(module), id: one?.id, setup: typeof one?.setup,
              keys: Object.keys(one ?? {{}}).sort(),
            }}) + "@@")
            """
        )
        assert result.returncode == 0, result.stdout + result.stderr
        found = json.loads(re.search(r"@@(.*)@@", result.stdout, re.S).group(1))
        assert found == {
            "exports": ["default"], "id": "multi-llm", "setup": "function",
            "keys": ["__testing", "execute", "id", "setup"],
        }

    def test_command_md_matches_render(self, built_package):
        """The command body is a faithful render of an authored template.

        It compares against **the same call ``build.py`` makes**, over the
        phase-current template, never against a post-processed render — which is
        what keeps the single-source contract true across the Phase 2 switch
        instead of contradicted by it.
        """
        built = (built_package / "dist" / "command.md").read_text("utf-8")
        assert built == pkg_build.command_body()

    def test_command_md_keeps_the_skill_dir_token(self, built_package):
        """``{SKILL_DIR}`` survives the render, for the plugin to resolve.

        ``render()`` already takes the baked prefix as a parameter, so passing
        the token *as* the prefix makes the substitution an identity and no
        sentinel round-trip is needed.
        """
        built = (built_package / "dist" / "command.md").read_text("utf-8")
        # Nothing absolute leaked in: no real skill dir, and no other spelling.
        assert str(SKILL_ROOT) not in built
        for spelling in ("${CLAUDE_SKILL_DIR}", "$MULTI_LLM_SKILL_DIR"):
            assert spelling not in built

    def test_command_md_names_only_the_tool(self, built_package):
        """Phase 2's bar: no dispatcher argv and no baked flag literal.

        The flags are code now, and a second spelling in prose is a template for
        reconstructing the shell route — which is the whole thing this route
        exists to remove. A terminal result proves nothing about which route ran;
        removing the alternative is what closes it.
        """
        built = (built_package / "dist" / "command.md").read_text("utf-8")
        for token in ("uv run", "multi_llm.py", "```bash", "```sh"):
            assert token not in built, (
                f"{token!r} is still in the command body: the expansion would "
                "hand the model a working shell command beside the tool"
            )
        for flag in ("--host opencode", "--yes", "--exec-subagents", "--detach"):
            assert flag not in built, f"baked flag {flag!r} is spelled in prose"
        assert "multi_llm" in built, "the body must name the tool it delegates to"

    def test_validation_counts_are_reported_only_when_the_result_has_them(self):
        """OpenCode racing run 4 (06): "On exit 0, report `validation_counts`"
        held for every mode, and the host wrote "`validation_counts`: not
        present in this result" after implement, which never carries them."""
        flat = " ".join(pkg_build.command_body().split())
        assert "On exit 0, report `validation_counts`" not in flat
        assert ("When the result carries `validation_counts` (a review phase's "
                "does), report them") in flat
        assert ("A result without that key has no counts to report, so do not "
                "mention them.") in flat

    def test_needs_human_rule_reaches_the_command_body(self):
        """The exit-3 decision rule is rendered into ``dist/command.md``.

        The slash-command body is one of the two instruction surfaces this
        route loads (the other is the tool description), so the rule reaches it
        through the ``{NEEDS_HUMAN_RULE}`` token — never as a literal in the
        template, which would be a fourth hand-typed copy of the sentence the
        incident turned on.
        """
        template = (SKILL_ROOT / pkg_build.COMMAND_TEMPLATE).read_text(
            encoding="utf-8"
        )
        assert template.count(cli_common.NEEDS_HUMAN_RULE_PLACEHOLDER) == 1
        assert mode_table.NEEDS_HUMAN_WORK_SENTENCE not in " ".join(
            template.split()
        ), "the command template spells the rule by hand; render the token"

        body = " ".join(pkg_build.command_body().split())
        assert cli_common.NEEDS_HUMAN_RULE_PLACEHOLDER not in body
        assert mode_table.NEEDS_HUMAN_RULE in body
        assert mode_table.NEEDS_HUMAN_WORK_SENTENCE in body

    def test_cli_surface_json_matches_render(self, built_package):
        """The generated surface is byte-identical to a fresh generation."""
        built = (built_package / "dist" / "cli-surface.json").read_text("utf-8")
        assert built == pkg_build.cli_surface_json()

    def test_default_mode_has_one_owner(self):
        """"No mode flag means `review-plan`" is spelled once, in `modes.py`.

        The rule used to be prose in two hand-written places with no constant
        behind either, and the tool description would have made a third copy.
        `modes.DEFAULT_MODE` closes that only if every surface actually renders
        from it, which is what this row asserts across all three:

        * the generated `cli-surface.json`, which the model-facing tool
          definition is assembled from;
        * every shim **template**, which carries the rule as the
          `{DEFAULT_MODE}` token in both places it states it (the step-2 prose
          and the worked example) and never as a literal, asserted on the
          template *and* on `host_install.render`'s output; and
        * the one shim nobody renders — Claude Code's hand-authored `SKILL.md`,
          whose `${CLAUDE_SKILL_DIR}` the host expands at load time, so its two
          sentences are literals by necessity and this is the only thing holding
          them to the constant.

        All three in-process: no build artifact, so a red row can only mean the
        sentences drifted.
        """
        default = mode_table.DEFAULT_MODE
        # The two sentences, composed from the constant rather than typed.
        rule = f"No mode flag means `{default}`."
        example = f"# {default} (the default)"

        assert pkg_build.cli_surface()["default_mode"] == default

        checked = []
        for host_id in sorted(caps.host_ids()):
            entry = caps.entry(host_id)
            relative = entry["shim"]["template"] or entry["shim"]["installed"]
            path = SKILL_ROOT / relative
            if not path.exists():
                continue
            checked.append(host_id)
            source = path.read_text(encoding="utf-8")
            if entry["shim"]["template"]:
                assert source.count(cli_common.DEFAULT_MODE_PLACEHOLDER) == 2, (
                    f"{relative} states the default-mode rule twice — the step-2 "
                    f"prose and the worked example — and both must be the "
                    f"{cli_common.DEFAULT_MODE_PLACEHOLDER} token, not a literal"
                )
                assert default not in source, (
                    f"{relative} spells {default!r} by hand; render it from "
                    "modes.DEFAULT_MODE instead"
                )
            # Rendered (or, for the unrendered reference shim, as authored):
            # both sentences read exactly as the constant dictates. Whitespace is
            # collapsed because the prose sentence wraps across lines.
            rendered = " ".join(
                host_install.render(
                    host_id, skill="/tmp/multi llm fixture/skill dir",
                    template=source,
                ).split()
            )
            for sentence in (rule, example):
                assert sentence in rendered, (
                    f"{relative}: the default-mode sentence is not the one "
                    f"modes.DEFAULT_MODE dictates.\n  expected: {sentence}"
                )

        assert checked == ["claude-code", "codex", "opencode"], (
            f"the shim corpus moved ({checked}); this row must keep covering "
            "the unrendered SKILL.md as well as every template"
        )

    def test_cli_surface_carries_the_needs_human_prose(self):
        """The exit-3 message, its option, the outcomes line — all Python's.

        Each is pinned by identity to its ``modes.py`` owner, the way the lede
        is. The outcomes line spells the four exit codes, so its numbers are
        held to ``cli_common.EXIT_*`` here — ``modes.py`` imports nothing by
        design and must not grow an import for it. The message is a template:
        Python expands neither token, so both must survive into the surface
        for the plugin to fill.
        """
        surface = pkg_build.cli_surface()
        assert surface["outcomes_line"] == mode_table.TOOL_OUTCOMES_LINE
        assert surface["needs_human_option"] == mode_table.NEEDS_HUMAN_OPTION
        assert surface["needs_human_message"] == mode_table.NEEDS_HUMAN_MESSAGE

        numbers = {
            name: int(code) for code, name in re.findall(
                r"(\d+) (done|error|nothing to do|needs a human)",
                surface["outcomes_line"],
            )
        }
        assert numbers == {
            "done": cli_common.EXIT_OK,
            "error": cli_common.EXIT_ERROR,
            "nothing to do": cli_common.EXIT_NOTHING_TO_DO,
            "needs a human": cli_common.EXIT_NEEDS_HUMAN,
        }

        message = surface["needs_human_message"]
        assert "{phase}" in message["template"] and "{error}" in message["template"]
        for clause in ("phase_incomplete", "phase_known", "review_completed"):
            assert "{phase}" in message[clause]
        assert "{error}" in message["error_known"]
        # The one sentence the incident turned on, in the message itself.
        assert mode_table.NEEDS_HUMAN_WORK_SENTENCE in message["template"]
        # The rule's order: stop, report, no other mode, no doing the work,
        # options only after the user picks one.
        template = message["template"]
        order = [
            template.index("Stop here"),
            template.index("Report to the user"),
            template.index("Do not run a different mode"),
            template.index(mode_table.NEEDS_HUMAN_WORK_SENTENCE),
            template.index("only after the user has picked one"),
        ]
        assert order == sorted(order), "the stop rule's clauses are out of order"

        # What the plugin selects the clauses from, all generated.
        states = surface["dispatcher"]["states"]
        assert states["needs_human"] == cli_common._STATE_BY_EXIT[
            cli_common.EXIT_NEEDS_HUMAN
        ]
        assert states["ok"] == cli_common._STATE_BY_EXIT[cli_common.EXIT_OK]
        for row in surface["modes"]:
            assert row["phase"] == mode_table.resolve(row["name"]).phase
        gate = surface["dispatcher"]["review_gate"]
        assert gate == mode_table.REVIEW_GATE
        assert mode_table.resolve(gate["mode"]) is not None
        # The flag is declared by the orchestrator's parser; the two spellings
        # are held together here rather than by an import modes.py may not
        # have.
        orchestrator = (SKILL_ROOT / "code_review_orchestrator.py").read_text(
            encoding="utf-8"
        )
        assert re.search(
            r"add_argument\(\s*['\"]" + re.escape(gate["flag"]) + r"['\"]",
            orchestrator,
        ), f"code_review_orchestrator.py no longer declares {gate['flag']}"

    def test_cli_surface_carries_the_generated_table(self):
        """Mode words, aliases, arity, summaries and detach bits, all derived.

        From Phase 2 this is where the model's entire mode vocabulary comes from,
        so a mode added to ``modes.py`` must appear here without an edit.
        """
        surface = pkg_build.cli_surface()
        assert surface["schema_version"] == pkg_build.SURFACE_SCHEMA_VERSION
        assert surface["default_mode"] == mode_table.DEFAULT_MODE
        assert surface["description_lede"] == mode_table.TOOL_DESCRIPTION_LEDE

        exposed = {row["name"] for row in surface["modes"]}
        assert exposed == {m.name for m in mode_table.user_facing_modes()}
        # Not `util` (a routing word), and not the install modes (npm's job).
        assert mode_table.UTIL_NAMESPACE not in exposed
        assert "install-host" not in exposed and "uninstall-host" not in exposed
        # `status` stays exposed: re-attaching is a tool call with mode "status",
        # and stopping a run is the abort/cancel/stop alias.
        assert "status" in exposed

        by_name = {row["name"]: row for row in surface["modes"]}
        for mode in mode_table.user_facing_modes():
            row = by_name[mode.name]
            assert row["positionals"] == list(mode.positionals)
            assert row["supports_detach"] is mode.supports_detach
            assert row["summary"] == mode.summary
            assert set(row["aliases"]) == {
                word for word, target in mode_table.ALIASES.items()
                if target == mode.name
            }

        detachable = {r["name"] for r in surface["modes"] if r["supports_detach"]}
        assert detachable == set(mode_table.DETACH_MODES) & exposed

    def test_default_uv_run_argv_carries_no_dev(self, built_package, monkeypatch):
        """``--no-dev`` is the default everywhere, and the override replaces.

        ``--frozen`` suppresses only the lockfile staleness check; it does not
        stop the sync, and ``uv run`` syncs the dev group by default. Measured
        against this tree: ``--frozen`` alone would install 17 packages,
        ``--frozen --no-dev`` installs one. So a first run pulls the whole dev
        group without it, and every offline posture fails on a package it never
        needed.
        """
        assert unattended.DEFAULT_UV_RUN_ARGS == ("--frozen", "--no-dev")
        monkeypatch.delenv(unattended.UV_RUN_ARGS_ENV, raising=False)
        assert unattended.uv_run_args() == ("--frozen", "--no-dev")

        # Blank and whitespace-only behave as unset, so a stray `export VAR=`
        # cannot silently re-enable the dev-group sync.
        for blank in ("", "   ", "\t\n"):
            monkeypatch.setenv(unattended.UV_RUN_ARGS_ENV, blank)
            assert unattended.uv_run_args() == ("--frozen", "--no-dev")

        # It REPLACES, never appends — which is what makes --no-sync
        # expressible at all: appended, it would sit beside the very sync the
        # setter is trying to suppress.
        monkeypatch.setenv(unattended.UV_RUN_ARGS_ENV, "--no-sync")
        assert unattended.uv_run_args() == ("--no-sync",)

        surface = json.loads(
            (built_package / "dist" / "cli-surface.json").read_text("utf-8")
        )
        assert surface["uv"]["default_run_args"] == ["--frozen", "--no-dev"]

    def test_the_no_dev_sync_installs_one_package(self, built_package, tmp_path):
        """Row 5b's second half: what that argv installs, asked of uv itself.

        The argv row above proves the flags are composed; this one proves what
        they buy against the *staged* lockfile — the runtime dependency and
        nothing from the dev group — with ``--dry-run --offline``, so uv
        resolves the plan from the lock without fetching or writing anything.
        The expected set is read from ``pyproject.toml``'s ``dependencies``,
        never typed here.
        """
        import tomllib

        uv = unattended.find_uv()
        if uv is None:
            _unavailable("uv is not installed")
        staged = built_package / "skills" / "multi-llm"
        env = dict(os.environ)
        env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
        env["UV_PROJECT_ENVIRONMENT"] = str(tmp_path / "venv")
        result = subprocess.run(
            [uv, "sync", *unattended.DEFAULT_UV_RUN_ARGS, "--dry-run", "--offline",
             "--project", str(staged)],
            capture_output=True, text=True, env=env, timeout=300,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        output = result.stdout + result.stderr
        planned = sorted(
            re.match(r"\s*\+\s*([A-Za-z0-9_.-]+)==", line).group(1).lower()
            for line in output.splitlines() if re.match(r"\s*\+\s*\S+==", line)
        )
        runtime = tomllib.loads(
            (SKILL_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )["project"]["dependencies"]
        expected = sorted(
            re.match(r"[A-Za-z0-9_.-]+", spec).group(0).lower() for spec in runtime
        )
        assert planned == expected and len(planned) == 1, (
            f"`uv sync --frozen --no-dev` would install {planned}, the runtime "
            f"dependencies are {expected}:\n{output}"
        )
        assert not (tmp_path / "venv").exists(), "the dry run created the venv"

    def test_package_is_built_before_every_pack(self):
        """Every Makefile recipe reaching npm runs ``build.py`` first.

        The other half of the manifest hook's backstop: the explicit call covers
        ``--ignore-scripts``, the hook covers a pack nobody routed through Make.
        A grep over the recipes, not a run — it needs no npm.
        """
        recipes = _makefile_recipes(REPO_ROOT / "Makefile")
        reached = False
        for target, body in recipes.items():
            if not any(
                re.search(r"\bnpm\s+(pack|publish)\b", line) for line in body
            ):
                continue
            assert body, f"{target!r} has an empty recipe"
            reached = True
            build_at = next(
                (i for i, line in enumerate(body) if "build.py" in line), None
            )
            npm_at = next(
                i for i, line in enumerate(body)
                if re.search(r"\bnpm\s+(pack|publish)\b", line)
            )
            assert build_at is not None and build_at < npm_at, (
                f"target {target!r} reaches npm without running build.py first, "
                "so it could ship a stale dist/ under --ignore-scripts"
            )
        assert reached, "no Makefile recipe packs or publishes — the grep is stale"


def _makefile_recipes(path: Path) -> dict:
    """``{target: [recipe lines]}``, with simple variables expanded.

    Enough of make's grammar for a grep — and the expansion is the load-bearing
    part: the recipes reach the build through a variable, so a parser that read
    the literal text would report that no target runs it and the guard would be
    green for the wrong reason.
    """
    text = path.read_text(encoding="utf-8")
    variables = dict(
        re.findall(r"^([A-Z_][A-Z0-9_]*)\s*:?=\s*(.*)$", text, re.M)
    )

    def expand(line: str, depth: int = 0) -> str:
        if depth > 5:
            return line
        replaced = re.sub(
            r"\$\(([A-Z_][A-Z0-9_]*)\)",
            lambda m: variables.get(m.group(1), m.group(0)),
            line,
        )
        return replaced if replaced == line else expand(replaced, depth + 1)

    recipes: dict = {}
    current = None
    for line in text.splitlines():
        if line.startswith("\t"):
            if current:
                recipes[current].append(expand(line.strip()))
            continue
        match = re.match(r"^([A-Za-z0-9_.\-/]+)\s*:(?!=)", line)
        current = match.group(1) if match else None
        if current and current not in recipes:
            recipes[current] = []
    return recipes


# ===========================================================================
# Argument validation and argv composition
# ===========================================================================

#: Tokens the JS verdict and ``cli_common.flag_present()`` must agree on.
#: Abbreviations, ``=`` forms, alias spellings, and a ``--host-something`` that
#: must **not** read as ``--host``.
RESERVED_CASES = [
    "--host", "--ho", "--h", "--host=codex", "--hos=x",
    "--yes", "--ye", "-y", "--non-interactive", "--non-int",
    "--exec-subagents", "--exec", "--exec-subagents=1",
    "--detach", "--det", "--if-not-running", "--if-not", "--max-detached",
    "--internal-worker", "--internal-run-id", "--internal-anything-new",
    "--interactive", "--inter", "-i", "--interactive=1",
    # Negatives: real options that must never read as a reserved abbreviation.
    "--host-something", "--models", "--quick", "--force", "--dry-run",
    "--view", "--wait", "--run-id", "--abort", "--no-dev", "--frozen",
    "plans/x.md", "-", "--",
]


class TestArguments:
    def test_worker_flags_are_reserved(self, built_package):
        """An **equivalence** with ``cli_common.flag_present()``.

        Not a list comparison: the JS verdict on each token must match Python's
        over a shared case table, so the guard cannot rot as the parent parser
        gains flags. Matching literal spellings does not close it — no parser in
        this tree passes ``allow_abbrev=False``, so argparse binds ``--ho``,
        ``--ye`` and ``--det`` to their full options, and a guard that scanned
        exact spellings was bypassable by typing three fewer characters.
        """
        surface = pkg_build.cli_surface()
        reserved_names = (
            surface["reserved_flags"]["exact"]
            + surface["reserved_flags"]["named_exception"]
        )

        verdicts = node_json(
            f"""
            const cases = {json.dumps(RESERVED_CASES)}
            emit(cases.map((token) => T.reservedHit(token, surface) !== null))
            """,
            built_package,
        )

        for token, js_says in zip(RESERVED_CASES, verdicts):
            python_says = cli_common.flag_present([token], *reserved_names) or any(
                token.split("=", 1)[0].startswith(prefix)
                for prefix in surface["reserved_flags"]["prefixes"]
            )
            assert js_says == python_says, (
                f"{token!r}: JS says reserved={js_says}, "
                f"cli_common.flag_present says {python_says}"
            )

        # The one negative worth naming: a real longer option is not an
        # abbreviation of a reserved one.
        assert verdicts[RESERVED_CASES.index("--host-something")] is False

    def test_reserved_set_is_exactly_the_composed_flags(self):
        """The set is closed by construction, not hand-picked.

        Any flag ``execute`` appends to the dispatcher argv is reserved, so a
        model can never duplicate one, contradict one, or change behaviour by
        restating one — plus the detach controls the launch/poll contract owns,
        and the whole ``--internal-`` prefix.

        ``--frozen``/``--no-dev`` are deliberately absent: they are *uv*
        arguments, composed before the ``--`` separator, while ``extra_flags`` is
        appended after it and reaches only the dispatcher. A model sending
        ``--no-dev`` there hands the dispatcher an unknown option and gets exit 3;
        reserving it would be reserving a name the plugin does not own on that
        side of the line.
        """
        surface = pkg_build.cli_surface()
        composed = {
            token for token in surface["baked_flags"] if token.startswith("-")
        }
        composed.add(surface["detach_flag"])
        reserved = set(surface["reserved_flags"]["exact"])
        assert composed <= reserved, f"composed but not reserved: {composed - reserved}"

        # Everything reserved beyond the composed set is named and justified.
        extra = reserved - composed
        assert extra == {
            "-y", "--non-interactive",       # the other two spellings of --yes
            "--if-not-running", "--max-detached",  # the detach controls
        }, f"unexplained reserved entries: {extra}"
        assert surface["reserved_flags"]["named_exception"] == [
            "--interactive", "-i"
        ]
        assert surface["reserved_flags"]["prefixes"] == [
            cli_common.INTERNAL_FLAG_PREFIX
        ]
        # Not on either side of the line, deliberately.
        for uv_flag in unattended.DEFAULT_UV_RUN_ARGS:
            assert uv_flag not in reserved

    def test_a_left_out_question_is_the_empty_one(self, built_package, uv_stub):
        """Racing re-run 3 (opencode 02b): the host model left `question` out of
        an apply-suggestions call and got `"question" must be a string, got
        undefined`."""
        launch = {"exit": 0, "stdout": [
            "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}
        result, calls = uv_stub.run(
            built_package, {"mode": "apply-suggestions", "plan": "p.md",
                            "extra_flags": []}, [launch, done])
        assert result["ok"] is True, result
        assert _dispatcher_argv(calls[0])[:2] == ["apply-suggestions", "p.md"]

    def test_a_question_error_says_what_to_send(self, built_package):
        out = node_json(
            """
            const missing = T.validateArgs(
              T.withAbsentQuestion({mode: "ask", plan: "p.md", extra_flags: []}), surface)
            const wrong = T.validateArgs(
              {mode: "review-plan", plan: "p.md", question: null, extra_flags: []}, surface)
            emit({missing: missing.error, wrong: wrong.error})
            """,
            built_package,
        )
        assert 'send the user\'s question as "question"' in out["missing"]
        assert out["wrong"].startswith(
            '"question" must be a string: the question for ask, "" (or the key left out)')

    def test_interactive_is_refused(self, built_package):
        """Interactive mode is unsupported here, and refused rather than
        substituted.

        The substitution branch would produce a *contradiction* rather than a
        double ``--yes``: the dispatcher rejects ``--detach`` beside
        ``--interactive`` at parse time. And dropping ``--detach`` does not help,
        because what is missing is a terminal, not time — ``--interactive``
        *forces* the two-step picker, and none of its three backends has a TTY
        here. The outcome would then depend on which picker binary is on the
        user's PATH, and an environment-dependent failure is the one shape an
        acceptance criterion must not have.
        """
        outcome = node_json(
            """
            const tokens = ["--interactive", "-i", "--inter", "--interactive=1"]
            emit(tokens.map((token) => {
              const r = T.validateArgs(
                {mode: "review-plan", plan: "p.md", question: "", extra_flags: [token]},
                surface,
              )
              return {ok: r.ok, error: r.error || ""}
            }))
            """,
            built_package,
        )
        for token, verdict in zip(
            ["--interactive", "-i", "--inter", "--interactive=1"], outcome
        ):
            assert verdict["ok"] is False, f"{token} was not refused"
            message = verdict["error"]
            # The refusal must name the alternatives, or a model acting on the
            # verb sentence's "only under --interactive" has nowhere to go.
            for alternative in ("--models", "--quick", "defaults.models"):
                assert alternative in message, (
                    f"{token}'s refusal does not name {alternative}"
                )
            assert "install-host" in message, "the file route is not named"

        # The positive half: the composed argv always carries --yes and never
        # --interactive.
        argv = node_json(
            """
            const row = T.resolveMode("review-plan", surface)
            emit(T.composeDispatcherArgv(
              row, {word: "review-plan", plan: "/w/p.md", question: "", extraFlags: []},
              surface,
            ))
            """,
            built_package,
        )
        assert "--yes" in argv and "--interactive" not in argv

    def test_tool_args_are_validated(self, built_package):
        """Every rejection case fails **before** spawning.

        The JSON-Schema fallback means ``parameters`` becomes ``Unknown`` and the
        host does no runtime validation at all, so a model can send
        ``{"mode": 42}``. Every one of these is hand-checked here or nowhere.
        """
        cases = [
            ({"mode": 42, "plan": "", "question": "", "extra_flags": []}, "mode"),
            ({"mode": "", "plan": "", "question": "", "extra_flags": []}, "mode"),
            ({"mode": "nope", "plan": "p", "question": "", "extra_flags": []},
             "unknown mode"),
            ({"mode": "review-plan", "plan": "", "question": "", "extra_flags": []},
             "plan"),
            ({"mode": "review-plan", "plan": "--flag", "question": "",
              "extra_flags": []}, "flag"),
            ({"mode": "init", "plan": "p.md", "question": "", "extra_flags": []},
             "no plan positional"),
            ({"mode": "review-plan", "plan": "p", "question": "why",
              "extra_flags": []}, "no question positional"),
            ({"mode": "ask", "plan": "p", "question": "", "extra_flags": []},
             "question"),
            ({"mode": "ask", "plan": "p", "question": "-why", "extra_flags": []},
             'may not begin with "-"'),
            ({"mode": "review-plan", "plan": "p", "question": "",
              "extra_flags": "--x"}, "extra_flags"),
            ({"mode": "review-plan", "plan": "p", "question": "",
              "extra_flags": [1]}, "extra_flags"),
            (None, "object"),
        ]
        verdicts = node_json(
            f"""
            const cases = {json.dumps([case for case, _ in cases])}
            emit(cases.map((args) => {{
              const r = T.validateArgs(args, surface)
              return {{ok: r.ok, error: r.error || ""}}
            }}))
            """,
            built_package,
        )
        for (args, needle), verdict in zip(cases, verdicts):
            assert verdict["ok"] is False, f"{args!r} was accepted"
            assert needle in verdict["error"], (
                f"{args!r} was rejected with the wrong reason: {verdict['error']!r}"
            )

        # One case per code-composed flag appearing in extra_flags: refused,
        # except a valueless one the surface lists as a no-op restatement
        # (`reserved_flags.redundant.flags`), which is accepted and dropped. A
        # bare `--host` (no value) is still refused.
        surface = pkg_build.cli_surface()
        composed = sorted(set([
            token for token in surface["baked_flags"] if token.startswith("-")
        ] + [surface["detach_flag"]] + surface["reserved_flags"]["exact"]))
        verdicts = node_json(
            f"""
            const flags = {json.dumps(composed)}
            emit(flags.map((flag) => T.validateArgs(
              {{mode: "review-plan", plan: "p.md", question: "", extra_flags: [flag]}},
              surface,
            )))
            """,
            built_package,
        )
        noop = set(surface["reserved_flags"]["redundant"]["flags"])
        for flag, verdict in zip(composed, verdicts):
            if flag in noop:
                assert verdict["ok"] is True and verdict["extraFlags"] == [], flag
                assert verdict["dropped"] == [flag], flag
            else:
                assert verdict["ok"] is False, (
                    f"{flag}, a flag the plugin composes, was accepted in extra_flags"
                )

    def test_an_equals_form_answer_is_forwarded_as_sent(self, built_package):
        """Live run 9 (OpenCode stop fix 02): the host sent
        `--human-task=T005=skip`; it is forwarded untouched, and the implement
        parser reads it as `--human-task T005=skip` (test_unattended.py)."""
        flags = ["--resume", "--human-task=T005=skip", "--human-task", "T002=done"]
        verdict = node_json(
            f"""
            emit(T.validateArgs(
              {{mode: "implement", plan: "p.md", question: "",
                extra_flags: {json.dumps(flags)}}},
              surface,
            ))
            """,
            built_package,
        )
        assert verdict["ok"] is True
        assert verdict["extraFlags"] == flags and verdict["dropped"] == []

    def test_composed_argv_order_and_empties(self, built_package):
        """Positionals precede every flag; an empty one contributes **zero**
        elements.

        Positionals must come first or the dispatcher's positional split stops
        early, and an empty plan or question must contribute nothing at all —
        never an empty-string element, which would read as a bare word and fail
        the arity check.
        """
        argvs = node_json(
            """
            const call = (mode, plan, question, extraFlags) => {
              const row = T.resolveMode(mode, surface)
              return T.composeDispatcherArgv(
                row, {word: mode, plan, question, extraFlags}, surface,
              )
            }
            emit({
              review: call("review-plan", "/w/p.md", "", []),
              init: call("init", "", "", []),
              ask: call("ask", "/w/p.md", "Why?", []),
              status: call("status", "/w/p.md", "", ["--view", "run"]),
              alias: call("abort", "/w/p.md", "", ["--run-id", "X"]),
              flags: call("review-plan", "/w/p.md", "", ["--models", "3"]),
            })
            """,
            built_package,
        )

        # The expected argv as a literal: this rule has no Python owner to
        # mirror, so this is where that half of the specification lives.
        assert argvs["review"] == [
            "review-plan", "/w/p.md",
            "--host", "opencode", "--yes", "--exec-subagents", "--detach",
        ]
        # init declares no positional, so it contributes zero elements — not "".
        assert argvs["init"] == [
            "init", "--host", "opencode", "--yes", "--exec-subagents",
        ]
        assert "" not in argvs["init"]
        assert argvs["ask"] == [
            "ask", "/w/p.md", "Why?",
            "--host", "opencode", "--yes", "--exec-subagents", "--detach",
        ]
        # status declares supports_detach False, so no --detach.
        assert "--detach" not in argvs["status"]
        assert argvs["status"][-2:] == ["--view", "run"]
        # extra_flags verbatim, in order, unreordered and unsplit.
        assert argvs["flags"][-2:] == ["--models", "3"]

    def test_an_alias_reaches_the_dispatcher_unexpanded(self, built_package):
        """``mode: "abort"`` composes ``abort``, never ``status``.

        Aliases travel unexpanded and the plugin never appends the flag one
        already contributes: ``ALIAS_FLAGS`` prepends ``--abort`` for
        abort/cancel/stop, so expanding the word here would compose a plain
        status *view* of a run the caller asked to stop.
        """
        argv = node_json(
            """
            const row = T.resolveMode("abort", surface)
            emit(T.composeDispatcherArgv(
              row, {word: "abort", plan: "/w/p.md", question: "", extraFlags: []},
              surface,
            ))
            """,
            built_package,
        )
        assert argv[0] == "abort"
        assert "--abort" not in argv, "the plugin appended the alias's own flag"
        # And the alias really does carry the flag on the Python side.
        assert mode_table.alias_flags("abort") == ("--abort",)

    def test_detach_only_for_detach_capable_modes(self, built_package):
        """``--detach`` for each of the fifteen (the twelve work modes and the
        three commit modes), and for neither ``status`` nor ``init``.

        A mode with ``supports_detach`` False **rejects** ``--detach`` with exit
        3, so appending it unconditionally would break exactly the two modes the
        re-attach and the scaffold path need.
        """
        surface = pkg_build.cli_surface()
        result = node_json(
            """
            emit(Object.fromEntries(surface.modes.map((row) => {
              const argv = T.composeDispatcherArgv(
                row,
                {word: row.name, plan: row.positionals.length ? "/w/p.md" : "",
                 question: row.positionals.length > 1 ? "q" : "", extraFlags: []},
                surface,
              )
              return [row.name, argv.includes(surface.detach_flag)]
            })))
            """,
            built_package,
        )
        exposed = {m["name"] for m in surface["modes"]}
        expected = {name: name in mode_table.DETACH_MODES for name in exposed}
        assert result == expected
        assert result["status"] is False and result["init"] is False
        assert sum(result.values()) == 15, (
            "the twelve work modes and the three commit modes, and only those")

    def test_argv_survives_shell_metacharacters(self, built_package):
        """Every value arrives at the child's ``sys.argv`` byte-for-byte.

        No shell is involved anywhere in the chain, and that is a contract rather
        than an implementation detail. ``plan``, ``question`` and ``extra_flags``
        are all model-controlled; on a composed command *string* the
        reserved-flag check — a *flag* check — would be the only thing standing
        between a model and a ``;`` inside a plan path, which is not a load a
        flag check can carry.
        """
        nasty = 'a b"c\'d $HOME `id` ;rm -rf / \\ \n end'
        observed = node_json(
            f"""
            const row = T.resolveMode("ask", surface)
            emit(T.composeDispatcherArgv(
              row,
              {{word: "ask", plan: {json.dumps("/w/" + nasty)},
               question: {json.dumps(nasty)}, extraFlags: [{json.dumps(nasty)}]}},
              surface,
            ))
            """,
            built_package,
        )
        assert observed[1] == "/w/" + nasty
        assert observed[2] == nasty
        assert observed[-1] == nasty

        # And no spawn in the chain sets a shell or names a shell binary.
        text = SRC_MJS.read_text(encoding="utf-8")
        assert "shell: false" in text
        assert not re.search(r"shell:\s*true", text)
        # Not a bare `\bexec\(`: `RegExp.prototype.exec` is the same five
        # letters and the banner parse legitimately uses it. What must be absent
        # is the child_process family, which is reached without a receiver.
        assert not re.search(r"(?<![.\w])(execSync|execFileSync|execFile|exec)\s*\(", text)
        for shell_binary in ('"/bin/sh"', '"bash"', '"sh"', '"cmd.exe"'):
            assert shell_binary not in text

    def test_child_is_spawned_without_a_shell(self):
        """(src) — an argv array, ``shell: false``, and an async ``spawn``.

        Only an async spawn can be interrupted by an abort at all, which is why
        the synchronous variants are excluded rather than merely discouraged.
        """
        text = SRC_MJS.read_text(encoding="utf-8")
        assert 'import { spawn } from "node:child_process"' in text
        assert "spawnSync" not in text
        # stdin at 'ignore' (/dev/null), so any path that does reach a prompt
        # gets EOF and a visible failure rather than blocking on a pipe nobody
        # writes to.
        assert '"ignore"' in text and "stdio" in text


# ===========================================================================
# The model-facing definition
# ===========================================================================

class TestToolDefinition:
    def test_tool_definition_matches_the_generated_surface(self, built_package):
        """The definition is byte-identical to a fresh assembly from the surface.

        Improvisation is decided by what the model reads in the tool list, not by
        ``execute`` being correct — so the registered definition is part of the
        design rather than an implementation detail. Two implementers would
        otherwise ship two different model-facing APIs, and the improvisation
        grader would have nothing fixed to grade against.
        """
        definition = node_json(
            """
            const host = opencode()
            await plugin.setup(host.ctx)
            const [tool] = host.seen.tools
            emit({
              names: host.seen.tools.map((one) => one.name),
              description: tool.description,
              input: tool.input,
              options: tool.options,
              hasExecute: typeof tool.execute === "function",
            })
            """,
            built_package,
        )
        surface = pkg_build.cli_surface()
        assert definition["names"] == [surface["tool_name"]] == [
            mode_table.TOOL_NAME
        ] == ["multi_llm"], (
            "the id is `multi_llm`: never versioned, never suffixed"
        )
        assert definition["hasExecute"]
        # In the model's own tool list, not only inside the code-running tool.
        assert definition["options"] == {"codemode": False}
        definition["args"] = definition["input"]["properties"]

        description = definition["description"]
        # Schema v4: the registered definition IS the surface's, byte for byte.
        assert description == surface["tool_description"]
        assert {
            name: prop["description"]
            for name, prop in definition["args"].items()
        } == surface["argument_descriptions"]
        # The lede is the only authored sentence, and it lives in modes.py.
        assert description.startswith(mode_table.TOOL_DESCRIPTION_LEDE)
        # Every mode word, alias and summary traces to the generated file.
        for row in surface["modes"]:
            assert row["summary"] in description
            assert row["name"] in description
            for alias in row["aliases"]:
                assert alias in description
        assert mode_table.DEFAULT_MODE in description
        # The outcomes line is the lede's sibling, wired in after the mode
        # block: `contains`, because the `startswith` pin above cannot see it,
        # and after the default-mode line so a model meets it beside the modes.
        assert mode_table.TOOL_OUTCOMES_LINE in description
        assert description.index(mode_table.TOOL_OUTCOMES_LINE) > (
            description.index(mode_table.DEFAULT_MODE)
        )
        assert description.index(mode_table.TOOL_OUTCOMES_LINE) < (
            description.index("Examples:")
        )

        # Four properties, each a defined empty value, and (schema v6) the
        # optional `revs`; `mode` a plain string and not an enum, because the
        # plugin's own refusal names the legal words.
        assert set(definition["args"]) == {
            "mode", "plan", "question", "extra_flags", "revs"}
        assert definition["args"]["revs"]["type"] == "string"
        assert definition["args"]["mode"]["type"] == "string"
        assert "enum" not in definition["args"]["mode"]
        assert definition["args"]["extra_flags"]["type"] == "array"
        # The arg descriptions state the rules, generated from the same table.
        assert "one argv element" in definition["args"]["plan"]["description"]
        assert "one argv element" in definition["args"]["question"]["description"]
        for flag in surface["reserved_flags"]["exact"]:
            assert flag in definition["args"]["extra_flags"]["description"]

    def test_only_what_a_call_cannot_do_without_is_required(self, built_package):
        """OpenCode refuses a call lacking a ``required`` key before the plugin
        sees it (measured on 2.6.7: "Missing key"), so the list is exactly the
        keys ``validateArgs`` itself refuses to go without."""
        found = node_json(
            """
            const full = { mode: "init", plan: "", question: "", extra_flags: [], revs: "" }
            const refused = Object.keys(full).filter((key) => {
              const { [key]: _, ...rest } = full
              return !T.validateArgs(T.withAbsentQuestion(rest), surface).ok
            })
            emit({ schema: T.toolInput(surface), refused })
            """,
            built_package,
        )
        assert found["schema"]["type"] == "object"
        assert sorted(found["schema"]["required"]) == sorted(found["refused"]) == [
            "extra_flags", "mode", "plan"]

    def test_the_registered_execute_returns_one_json_string(self, built_package):
        """``content`` is all a model is shown of a result, so the whole envelope
        travels in it as one JSON string. A rejected mode is the cheap terminal
        branch: it returns before any spawn, and asks for no permission."""
        outcome = node_json(
            """
            const host = opencode()
            await plugin.setup(host.ctx)
            const r = await host.seen.tools[0].execute(
              {mode: "definitely-not-a-mode", plan: "", question: "", extra_flags: []},
              toolContext(),
            )
            emit({keys: Object.keys(r), parsed: JSON.parse(r.content),
                  asked: host.seen.asserted.length})
            """,
            built_package,
        )
        assert outcome["keys"] == ["content"]
        assert outcome["parsed"]["ok"] is False
        assert outcome["parsed"]["state"] == "error"
        assert outcome["asked"] == 0

    def test_the_description_carries_worked_examples(self, built_package):
        """``init`` with three empties, ``ask`` with a question, an unexpanded
        alias, and a mode with ``extra_flags``.

        Examples travel inside the description, where every model reads them.
        Rendered by
        ``packaging/common/surface.py`` since schema v4, so this reads them out
        of the surface's ``tool_description`` — the string the plugin
        registers unchanged (``test_tool_definition_matches_the_generated_surface``).
        """
        description = pkg_build.cli_surface()["tool_description"]
        block = description.split("\nExamples:\n", 1)[1]
        examples = [json.loads(line) for line in block.splitlines()]
        by_mode = {e["mode"]: e for e in examples}
        assert by_mode["init"] == {
            "mode": "init", "plan": "", "question": "", "extra_flags": []
        }
        assert by_mode["ask"]["question"]
        # An alias, unexpanded, carrying extra flags.
        aliases = set(mode_table.ALIASES)
        assert aliases & set(by_mode), "no alias among the worked examples"
        # Schema v6: a range mode's example carries `revs` (and `plan` empty,
        # the context plan in extra_flags); every other one the four keys.
        ranging = {row.name for row in mode_table.user_facing_modes()
                   if mode_table.POS_REVS in row.positionals}
        assert ranging & set(by_mode), "no range mode among the worked examples"
        for example in examples:
            keys = {"mode", "plan", "question", "extra_flags"}
            if example["mode"] in ranging:
                keys.add("revs")
                assert example["plan"] == "" and example["revs"]
                assert example["extra_flags"][0] == "--context-plan"
            assert set(example) == keys


# ===========================================================================
# setup: the command, a degraded payload, a command that hides this one, unload
# ===========================================================================

def _broken_package(directory: Path, surface: dict | None = None) -> Path:
    """The plugin beside a payload lacking ``command.md`` (and the surface)."""
    (directory / "dist").mkdir(parents=True)
    shutil.copy2(SRC_MJS, directory / "dist" / "index.mjs")
    if surface is not None:
        (directory / "dist" / "cli-surface.json").write_text(
            json.dumps(surface), encoding="utf-8")
    return directory


def _set_up(package: Path, script: str):
    """Run *script* after ``setup`` on the harness's host: its payload and stderr."""
    result = run_node(
        f"""
        const {{ default: plugin }} = await import({json.dumps(module_url(package))})
        const T = plugin.__testing
        const emit = (value) => console.log("@@" + JSON.stringify(value) + "@@")
        {HARNESS_JS}
        const host = opencode()
        const cleanup = await plugin.setup(host.ctx)
        """ + textwrap.dedent(script)
    )
    assert result.returncode == 0, "the plugin threw:\n" + result.stderr
    found = re.search(r"@@(.*)@@", result.stdout, re.S)
    assert found, result.stdout + result.stderr
    return json.loads(found.group(1)), result.stderr


class TestSetup:
    REGISTERED = """
        emit({ tools: host.seen.tools.map((t) => t.name),
               commands: host.seen.commands.map((c) => c.name) })
    """

    def test_the_command_submits_the_typed_text_then_the_instructions(
        self, built_package
    ):
        """The text exactly as typed, a blank line, then the generated body.

        The body speaks of the argument text *above* it, and an attachment's
        ``mention`` offsets point into what was typed, so the typed text is
        first and nothing in it is a pattern: ``$1``, ``$&`` and ``$ARGUMENTS``
        are the user's words.
        """
        typed = "--review-plan \"p x.md\" $1 $& $ARGUMENTS 'q' -x\n  second line "
        files = [{"uri": "file:///w/a.txt", "mention": {"start": 0, "end": 3, "text": "a"}}]
        got, _ = _set_up(
            built_package,
            f"""
            const [command] = host.seen.commands
            const run = (prompt, delivery) =>
              command.execute({{ sessionID: "ses_9", prompt, delivery }})
            await run({{ text: {json.dumps(typed)}, files: {json.dumps(files)},
                         agents: [], skills: [{{ id: "s" }}], later: 1 }}, "queue")
            await run({{ text: "" }}, "steer")
            emit({{ name: command.name, description: command.description,
                    prompts: host.seen.prompts, names: host.seen.commands.length }})
            cleanup()
            """,
        )
        assert got["name"] == "multi-llm" and got["names"] == 1
        assert got["description"], "the frontmatter description was dropped"
        body = pkg_build.command_body().split("---\n", 2)[2].lstrip()
        first, empty = got["prompts"]
        head, instructions = first["text"].split("\n\n# Multi-LLM", 1)
        assert head == typed
        assert ("# Multi-LLM" + instructions).split("{SKILL_DIR}")[0] == (
            body.split("{SKILL_DIR}")[0])
        assert "{SKILL_DIR}" not in first["text"]
        assert empty["text"] == "\n\n# Multi-LLM" + instructions
        # Everything else the user's prompt carried rides along.
        assert {k: v for k, v in first.items() if k != "text"} == {
            "sessionID": "ses_9", "files": files, "agents": [],
            "skills": [{"id": "s"}], "later": 1, "delivery": "queue",
        }
        assert empty["delivery"] == "steer" and empty["sessionID"] == "ses_9"

    def test_a_broken_payload_degrades_rather_than_throwing(self, tmp_path):
        """No ``command.md`` and no surface: warned, nothing registered. A throw
        out of ``setup`` would lose the plugin with nothing on screen."""
        got, stderr = _set_up(_broken_package(tmp_path / "broken"), self.REGISTERED)
        assert got == {"tools": [], "commands": []}
        assert "[multi-llm]" in stderr, "the degradation was not warned"

    def test_a_right_version_wrong_shape_surface_degrades_rather_than_throwing(
        self, tmp_path
    ):
        """A surface ``loadSurface`` passes and the builders cannot read warns.

        It checks the version and a few fields, so the TypeError comes later,
        out of ``toolDescription``/``toolArgs``.
        """
        surface = {k: v for k, v in pkg_build.cli_surface().items()
                   if k not in ("argument_descriptions", "tool_description")}
        got, stderr = _set_up(
            _broken_package(tmp_path / "wrong-shape", surface), self.REGISTERED)
        assert got["tools"] == [], (
            "the tool registered against a surface the builders cannot read"
        )
        assert "[multi-llm]" in stderr, "the degradation was not warned"
        assert "reinstall" in stderr, (
            "the warning named no repair the user can act on"
        )

    @pytest.mark.parametrize("domain", ["tool", "command", "event"])
    def test_a_host_that_refuses_a_registration_loses_only_that(
        self, built_package, domain
    ):
        got, stderr = _set_up(
            built_package,
            f"""
            const broken = opencode({{ {domain}: {{
              transform: async () => {{ throw new Error("REFUSED") }},
              subscribe: () => {{ throw new Error("REFUSED") }},
            }} }})
            await plugin.setup(broken.ctx)
            await new Promise((resolve) => setTimeout(resolve, 20))
            emit([broken.seen.tools.length, broken.seen.commands.length])
            """,
        )
        assert got == {"tool": [0, 1], "command": [1, 0], "event": [1, 1]}[domain]
        assert "REFUSED" in stderr

    def test_a_config_command_that_hides_the_plugins_is_reported(self, built_package):
        """OpenCode 2 gives the name to the config file's command.

        The file's commands join the registry after every plugin is set up, so
        ``setup`` itself sees only the plugin's own; ``command.updated`` follows.
        Said once per appearance, with a command that exists.
        """
        shim = re.search(
            r'^description: "(.*)"$',
            (SKILL_ROOT / "hosts/opencode/shim.md.tmpl").read_text("utf-8"), re.M)
        got, stderr = _set_up(
            built_package,
            f"""
            const own = {{ name: "multi-llm", description: host.seen.commands[0].description }}
            const shim = {{ name: "multi-llm", description: {json.dumps(shim.group(1))} }}
            for (const one of [own, shim, shim, own, shim]) {{
              host.seen.listed = [{{ name: "init" }}, one]
              await host.updated()
            }}
            emit(own.description)
            """,
        )
        # The registry says nothing of either but its description.
        assert got != shim.group(1)
        warned = [line for line in stderr.splitlines() if "[multi-llm]" in line]
        assert len(warned) == 2, warned
        assert "hides this plugin's command" in warned[0]
        assert "uninstall-host opencode" in warned[0], (
            "the collision was not reported with a repair the user can run"
        )

    def test_the_cleanup_ends_the_subscription(self, built_package):
        got, stderr = _set_up(
            built_package,
            """
            const asked = []
            host.ctx.command.list = async () => { asked.push(1); return { data: [] } }
            cleanup()
            await host.updated()
            emit(asked.length)
            """,
        )
        assert got == 0
        assert "[multi-llm]" not in stderr


# ===========================================================================
# uv preflight
# ===========================================================================

class TestUvPreflight:
    def test_uv_preflight_resolution_and_refusal(self, built_package, tmp_path):
        """The JS probe mirrors ``unattended.find_uv()`` **branch for branch**.

        Probe order is ``$MULTI_LLM_UV`` → PATH → the candidate list; a PATH hit
        wins over every candidate path; and an override that is **not a file**
        falls through to PATH rather than failing.
        """
        fake_path_uv = tmp_path / "bin" / "uv"
        fake_path_uv.parent.mkdir(parents=True)
        fake_path_uv.write_text("#!/bin/sh\n")
        fake_path_uv.chmod(0o755)
        override = tmp_path / "override-uv"
        override.write_text("#!/bin/sh\n")
        override.chmod(0o755)

        def probe(env):
            return node_json(
                f"emit(T.findUv(surface, {json.dumps(env)}))", built_package
            )

        # 1. The override wins.
        assert probe({
            "MULTI_LLM_UV": str(override), "PATH": str(fake_path_uv.parent)
        }) == str(override)
        # 2. An override that is not a file falls THROUGH to PATH — it does not
        #    fail. That is the branch a list-only comparison would miss.
        assert probe({
            "MULTI_LLM_UV": str(tmp_path / "nope"),
            "PATH": str(fake_path_uv.parent),
        }) == str(fake_path_uv)
        # 3. PATH wins over every candidate path.
        assert probe({"PATH": str(fake_path_uv.parent)}) == str(fake_path_uv)
        # 4. Nothing anywhere — and the home directory has to be isolated, or
        #    the candidate list finds the developer's own uv and the row proves
        #    nothing about the empty case.
        empty_home = tmp_path / "nohome"
        empty_home.mkdir()
        assert probe({
            "PATH": str(tmp_path / "empty"),
            "HOME": str(empty_home),
            "USERPROFILE": str(empty_home),
        }) is None

        # 5. The candidate list is reached when PATH misses, and it is the
        #    generated one — element for element, including the two `.exe`
        #    entries that are the entire Windows story.
        surface = pkg_build.cli_surface()
        assert surface["uv"]["candidates"] == list(unattended.UV_CANDIDATES)
        planted = empty_home / ".local" / "bin"
        planted.mkdir(parents=True)
        (planted / "uv").write_text("#!/bin/sh\n", encoding="utf-8")
        (planted / "uv").chmod(0o755)
        assert probe({
            "PATH": str(tmp_path / "empty"),
            "HOME": str(empty_home),
            "USERPROFILE": str(empty_home),
        }) == str(planted / "uv")

    def test_the_uv_message_is_read_from_the_packaged_tree(self, built_package):
        """``hosts/uv-missing.txt`` verbatim — never a string literal in JS.

        The wording lives in exactly one place. A plugin that carried its own
        copy would be a second owner of a message the file route already prints.
        """
        served = node_json(
            "emit(T.uvMissingText({ ...surface, uv: { ...surface.uv, "
            "missing_server_note: null } }))", built_package)
        shipped = (
            built_package / "skills" / "multi-llm" / "hosts" / "uv-missing.txt"
        ).read_text("utf-8").rstrip("\n")
        assert served == shipped
        assert served == unattended.uv_missing_text().rstrip("\n")
        # And the JS holds no copy of it.
        body = SRC_MJS.read_text(encoding="utf-8")
        for line in shipped.splitlines():
            if len(line.strip()) > 40:
                assert line.strip() not in body

    def test_the_uv_message_names_the_servers_own_path(self, built_package):
        """The tool runs in the OpenCode server, whose PATH is the one it was
        started with. The shipped advice (restart the shell) does not reach it,
        so the surface's sentence says what was searched and how to change it."""
        served = node_json(
            "emit(T.uvMissingText(surface, "
            "{ PATH: '/a/bin:/b/bin', Path: '/a/bin:/b/bin' }))", built_package)
        note = mode_table.UV_MISSING_SERVER_NOTE
        assert pkg_build.cli_surface()["uv"]["missing_server_note"] == note
        assert served.endswith(
            note.replace("{path}", "/a/bin:/b/bin").replace("{env}", unattended.UV_ENV))
        assert served.startswith(unattended.uv_missing_text().rstrip("\n"))

    def test_a_crlf_message_file_is_served_without_a_carriage_return(
        self, built_package
    ):
        """A checkout that converted the file to CRLF (``core.autocrlf``, Git
        for Windows' default) reads as the same message: the trailing-newline
        trim once left the last line's ``\\r`` behind."""
        served = node_json(
            """
            const fs = (await import("node:fs")).default
            const real = fs.readFileSync
            fs.readFileSync = (file, ...rest) =>
              String(real(file, ...rest)).replace(/\\n/g, "\\r\\n")
            const crlf = T.uvMissingText(surface)
            fs.readFileSync = real
            emit([crlf, T.uvMissingText(surface)])
            """,
            built_package,
        )
        crlf, lf = served
        assert "\r" not in crlf
        assert crlf == lf

    def test_uv_on_a_path_the_platform_spells_differently_is_found(
        self, built_package, tmp_path
    ):
        """Windows spells the variable ``Path``, and ``execute``'s copy keeps it.

        ``process.env`` is case-insensitive there; the object ``execute`` spreads
        out of it is not, so a probe reading ``env.PATH`` walked no directory at
        all and called a uv that is on the PATH missing. Forced to ``win32`` so
        the row means the same on every runner.
        """
        uv = tmp_path / "bin" / "uv.exe"
        uv.parent.mkdir(parents=True)
        uv.write_text("not a real uv\n", encoding="utf-8")
        uv.chmod(0o755)
        found = node_json(
            f"""
            Object.defineProperty(process, "platform", {{ value: "win32" }})
            emit(T.findUv(surface, {{ Path: {json.dumps(str(uv.parent))} }}))
            """,
            built_package,
        )
        assert found == str(uv)

    def test_a_missing_uv_refuses_rather_than_falling_back(self, built_package, tmp_path):
        """No bare-``python`` fallback, ever.

        The skill's dependencies are pinned in ``uv.lock`` and resolved by
        ``uv run`` from ``pyproject.toml``, so a bare interpreter turns a clear
        "install uv" into a ``ModuleNotFoundError`` or, worse, a silently wrong
        dependency version mid-fan-out.
        """
        outcome = node_json(
            f"""
            const saved = process.env.PATH
            process.env.PATH = {json.dumps(str(tmp_path / "empty"))}
            delete process.env.MULTI_LLM_UV
            delete process.env.HOME
            process.env.HOME = {json.dumps(str(tmp_path / "nohome"))}
            const r = await plugin.execute(
              {{mode: "review-plan", plan: "p.md", question: "", extra_flags: []}},
              calling({json.dumps(str(tmp_path))}), surface,
            )
            process.env.PATH = saved
            emit({{state: r.state, ok: r.ok, message: r.message}})
            """,
            built_package,
        )
        assert outcome["ok"] is False
        assert outcome["state"] == "needs-human"
        assert "UV_MISSING" in outcome["message"] or "uv" in outcome["message"]
        assert outcome["message"].startswith("[UV_MISSING] uv is required and could not be found.")
        assert "uv run --project" in outcome["message"]


# ===========================================================================
# The execute state machine
# ===========================================================================

#: Runs a stub script from inside the interpreter, for a platform whose
#: ``spawn`` cannot start the script itself (see :func:`spawnable_stub`).
#: ``sitecustomize`` is imported before Python looks at its command line, which
#: is what lets the ``run --frozen ...`` the plugin passes to its "uv" go to the
#: script untouched instead of being taken for a script name. The script sees
#: the argv it would have had as an executable, ``sys.argv[1:]`` included.
_STUB_SITECUSTOMIZE = '''\
import os, runpy, sys, traceback

# Taken out of the environment: a Python the script starts is not the stub.
script = os.environ.pop("MLLM_STUB_SCRIPT", None)
if script:
    # What a shebang script gets on POSIX: UTF-8 (the plugin decodes utf8) and a
    # bare "\\n" (Windows would write "\\r\\n" into the pipe).
    sys.stdout.reconfigure(encoding="utf-8", newline="\\n")
    sys.stderr.reconfigure(encoding="utf-8", newline="\\n")
    sys.argv = [script, *sys.argv]
    try:
        runpy.run_path(script, run_name="__main__")
        code = 0
    except SystemExit as stop:
        code = stop.code if isinstance(stop.code, int) else int(stop.code is not None)
    except BaseException:
        traceback.print_exc()
        code = 1
    sys.stdout.flush()
    sys.stderr.flush()
    # Not a return: a returning sitecustomize would let Python go on to open
    # the "script" `run`.
    os._exit(code)
'''


def spawnable_stub(directory: Path, name: str, source: str) -> tuple[Path, dict]:
    """Write *source* as an executable the plugin can ``spawn``.

    Returns ``(executable, environment)``: point ``MULTI_LLM_UV`` at the first
    and add the second to the environment the plugin runs in.

    POSIX runs the shebang script as it stands. Windows has no shebang:
    ``CreateProcess`` starts a PE image and nothing else, and since Node 20.12
    ``spawn`` refuses a ``.cmd`` outside a shell, which this plugin never uses
    (``shell: false`` is the point of the file). So there the "executable" is an
    interpreter and the script rides in ``sitecustomize``. It is the **base**
    interpreter, not a venv's ``python.exe``: that one is a launcher that starts
    the real interpreter as a child, so killing it (every abort row does) would
    leave the stub running.
    """
    stub = directory / name
    stub.write_text(source, encoding="utf-8")
    if os.name != "nt":
        stub.chmod(0o755)
        return stub, {}
    launcher = directory / "stub-launcher"
    launcher.mkdir(exist_ok=True)
    (launcher / "sitecustomize.py").write_text(_STUB_SITECUSTOMIZE, encoding="utf-8")
    inherited = os.environ.get("PYTHONPATH")
    return Path(getattr(sys, "_base_executable", sys.executable)), {
        "PYTHONPATH": os.pathsep.join(filter(None, [str(launcher), inherited])),
        "MLLM_STUB_SCRIPT": str(stub),
    }


#: A `uv` replacement that records its argv and replays scripted exits. Every
#: poll-loop row drives the real `execute` through this, so the loop's control
#: flow is exercised rather than asserted about.
def _abort_after_call(log: Path, call: int, settle_ms: int, reason: str = "") -> str:
    """JS defining ``controller``, aborted *settle_ms* after the uv stub's
    *call*-th child logged its argv (the stub logs before it prints), with a
    20 s backstop so a row whose child never starts fails instead of hanging.

    Off the argv log rather than a bare timer: a timer picks its moment by how
    fast the machine is, and on a loaded CI runner (four xdist workers on four
    cores) a 400 ms timer fired before the launcher had printed its run id."""
    return f"""
            const fs = await import("node:fs")
            const controller = new AbortController()
            const started = () => {{
              try {{
                return fs.readFileSync({json.dumps(str(log))}, "utf8")
                  .split("\\n").filter(Boolean).length
              }} catch {{ return 0 }}
            }}
            const watcher = setInterval(() => {{
              if (started() < {call}) return
              clearInterval(watcher)
              setTimeout(() => controller.abort({reason}), {settle_ms}).unref?.()
            }}, 10)
            watcher.unref?.()
            setTimeout(() => controller.abort({reason}), 20000).unref?.()
    """


UV_SCRIPT_STUB = r'''#!/usr/bin/env python3
"""Replay a scripted sequence of dispatcher outcomes, recording every argv."""
import json, os, subprocess, sys, time

log = os.environ["STUB_LOG"]
script = json.loads(
    open(os.environ["STUB_SCRIPT_FILE"], encoding="utf-8").read()
    if os.environ.get("STUB_SCRIPT_FILE") else os.environ["STUB_SCRIPT"]
)
argv = sys.argv[1:]

# `util next-command <plan> --blocked <mode> --host <id>` (issue #5): answered
# from the environment and logged apart, so it takes no step of the run's own
# script and no line of the argv log the rows count.
if "--blocked" in argv:
    with open(log + ".resume", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(argv) + "\n")
    if os.environ.get("STUB_RESUME_FAIL"):
        sys.exit(1)
    plan, mode = argv[argv.index("--") + 5], argv[argv.index("--blocked") + 1]
    # The real lookup answers only for a phase with something to resume:
    # `STUB_RESUME_ONLY` names the modes this one answers for (unset: all).
    only = os.environ.get("STUB_RESUME_ONLY")
    if only is not None and mode not in only.split(","):
        print("MULTI_LLM_RESULT: " + json.dumps({
            "mode": "util next-command", "state": "done", "exit": 0,
            "artifacts": [], "next": None}))
        sys.exit(0)
    command = os.environ.get("STUB_RESUME_COMMAND") or (
        "/multi-llm --" + mode + " " + plan + " --resume")
    # `STUB_RESUME_EXTRA`: more `user_resume` keys (fix round 14: the resume's
    # `flags`, the stop's `answers` and `answers_text`), merged as given.
    step = {"phase": mode, "command": command}
    step.update(json.loads(os.environ.get("STUB_RESUME_EXTRA") or "{}"))
    print("MULTI_LLM_RESULT: " + json.dumps({
        "mode": "util next-command", "state": "done", "exit": 0, "artifacts": [],
        "next": None, "user_resume": step}))
    sys.exit(0)

with open(log, "a", encoding="utf-8") as handle:
    handle.write(json.dumps(argv) + "\n")
# One line per child when a row asks for it, in spawn order: the variables
# the plugin hands the dispatcher (the route signal, the session model, uv).
if os.environ.get("STUB_ENV_LOG"):
    with open(os.environ["STUB_ENV_LOG"], "a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            key: value for key, value in os.environ.items()
            if key.startswith("MULTI_LLM_")}) + "\n")

# Count how many calls have happened, and pick this call's scripted outcome.
with open(log, "r", encoding="utf-8") as handle:
    index = sum(1 for _ in handle) - 1

step = script[index] if index < len(script) else script[-1]
# `worker` starts the run in a session of its own, as `detach.launch()` does, and
# `before` is the time the launcher then takes to print the banner naming it.
if step.get("worker"):
    worker = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with open(log + ".pids", "w", encoding="utf-8") as handle:
        json.dump({"launcher": os.getpid(), "worker": worker.pid}, handle)
time.sleep(step.get("before", 0))
for line in step.get("stdout", []):
    print(line, flush=True)
for line in step.get("stderr", []):
    print(line, file=sys.stderr, flush=True)
# `sleep` is what makes the *launch window* reachable: the banner is already on
# the parent's pipe and the daemonised worker is already alive, so a
# cancellation arriving here kills a launcher that has claimed a run.
time.sleep(step.get("sleep", 0))
sys.exit(step.get("exit", 0))
'''


@pytest.fixture
def uv_stub(tmp_path):
    """A stubbed uv plus a helper that drives ``execute`` against it."""
    stub, launch_env = spawnable_stub(tmp_path, "uv-stub", UV_SCRIPT_STUB)
    #: What a row hands the plugin so that it runs this stub as its uv.
    uv_env = {"MULTI_LLM_UV": str(stub), **launch_env}
    log = tmp_path / "argv.log"

    class Driver:
        path = stub
        env = uv_env
        log_path = log

        def run(self, package, args, script, ctx=None, extra_env=None):
            log.write_text("", encoding="utf-8")
            # Through a file, never the environment: one row scripts a stdout
            # body deliberately larger than the retention budget, and that body
            # also exceeds ARG_MAX.
            script_path = tmp_path / "script.json"
            script_path.write_text(json.dumps(script), encoding="utf-8")
            env = {
                **uv_env,
                "STUB_LOG": str(log),
                "STUB_SCRIPT_FILE": str(script_path),
            }
            env.update(extra_env or {})
            anchor = (ctx or {"directory": str(tmp_path)})["directory"]
            result = node_json(
                f"""
                emit(await plugin.execute(
                  {json.dumps(args)}, calling({json.dumps(anchor)}), surface,
                ))
                """,
                package,
                env=env,
            )
            calls = [
                json.loads(line)
                for line in log.read_text(encoding="utf-8").splitlines() if line
            ]
            return result, calls

        def relay(
            self, package, args, script, *,
            progress_js="(update) => { updates.push(update) }",
            extra_env=None, abort_on_call=None, signal="signal",
        ):
            """``run``'s sibling for the rows about the mid-run relay.

            ``run`` composes its call from JSON, and JSON cannot carry a
            function, while the relay's entire contract is a callback. So this
            records every ``progress`` update and returns them beside the result
            and the argv log. *progress_js* ``None`` leaves the callback out.

            ``abort_on_call=n`` hands ``execute`` a real ``AbortSignal`` and
            fires it a moment after the stub's *n*-th child starts, as the
            call's ``signal`` or, with ``signal="disposed"``, as the unloading of
            the plugin instance. It is driven off the argv log rather than off a
            bare timer because a timer picks its child by how fast the machine
            is; the short settle after the log line is what makes the abort
            land *after* that child's stdout, the stub recording its argv
            before it prints. A backstop fires it anyway, so a row whose child
            never starts fails rather than hangs on a scripted sleep.
            """
            log.write_text("", encoding="utf-8")
            script_path = tmp_path / "script.json"
            script_path.write_text(json.dumps(script), encoding="utf-8")
            env = {
                **uv_env,
                "STUB_LOG": str(log),
                "STUB_SCRIPT_FILE": str(script_path),
            }
            env.update(extra_env or {})
            # Omitted entirely rather than set to null: a context that carries
            # no callback is the condition, and a key holding null is not it.
            extra = "" if progress_js is None else f"progress: {progress_js},"
            abort_js = ""
            if abort_on_call is not None:
                reason = "T.UNLOADED" if signal == "disposed" else ""
                abort_js = _abort_after_call(log, abort_on_call, 250, reason)
                extra += f"{signal}: controller.signal,"
            payload = node_json(
                f"""
                const updates = []
                {abort_js}
                const answer = await plugin.execute(
                  {json.dumps(args)},
                  calling({json.dumps(str(tmp_path))}, {{ {extra} }}),
                  surface,
                )
                emit({{result: answer, updates}})
                """,
                package,
                env=env,
            )
            calls = [
                json.loads(line)
                for line in log.read_text(encoding="utf-8").splitlines() if line
            ]
            return payload["result"], calls, payload["updates"]

    return Driver()


def _dispatcher_argv(call):
    """The dispatcher's own argv, i.e. everything after the ``--`` separator."""
    return call[call.index("--") + 3:]  # skip "--", "python", "<script>"


def word(path) -> str:
    """*path* as a dispatcher command prints it (``cli_common._quote``): bare on
    POSIX, single-quoted where it holds a backslash — a Windows path, which a
    scripted line spelled bare would hand ``splitPosix`` as escapes. The
    codex suite's helper of the same name."""
    return shlex.quote(str(path))


def _terminal(package, child, values):
    """``terminalResult`` on a synthetic child, under node."""
    defaults = {
        "code": 3, "argv": ["uv", "run"], "stdout": "", "stderr": "",
        "result": None, "resultRaw": None, "truncated": False, "banner": {},
        "aborted": False, "timedOut": False, "spawnError": None,
    }
    return node_json(
        f"""
        emit(T.terminalResult(
          {json.dumps({**defaults, **child})},
          {{ anchor: "/anchor", surface, values: {json.dumps(values)} }},
        ))
        """,
        package,
    )


def _filled(clause: str, **vars) -> str:
    """A surface clause with its tokens filled the way the plugin fills them."""
    for key, value in vars.items():
        clause = clause.replace("{" + key + "}", value)
    return clause


class TestNeedsHumanMessage:
    """The exit-3 ``message`` is the surface's template, filled — and true.

    Four paths land in the needs-human branch and exit 3 means something
    different on each: a foreground gate (the phase never ran), a detached
    worker's death seen through the poll (the run died, and the poll's own
    result line names no phase), an unparsable line (nothing ran) and a
    completed ``review-code --fail-on-high`` (the review finished and wants a
    decision). The phase word therefore comes from the launch, never the
    payload, and "did not complete" is claimed only where it holds. The
    expected fragments are built from ``cli_surface()``'s clauses rather than
    typed, so a rewording moves these rows with the constant and only a
    *dropped* clause turns one red.
    """

    RESULT = {
        "mode": "review-plan", "phase": "review-plan", "state": "needs-human",
        "exit": 3, "artifacts": [], "next": None,
    }
    VALUES = {
        "word": "review-plan", "plan": "p.md", "question": "", "extraFlags": [],
    }

    @staticmethod
    def _text():
        return pkg_build.cli_surface()["needs_human_message"]

    @staticmethod
    def _rule_tail(text):
        """Everything after the two tokens: the stop/report/never rule."""
        return text["template"].split("{error}", 1)[1].strip()

    def test_foreground_gate_names_the_phase_and_the_whole_rule(
        self, built_package
    ):
        text = self._text()
        stdout = "ERROR: the gate refused\n"
        stderr = "the executor could not resolve the runner\n"
        result = _terminal(
            built_package,
            {"stdout": stdout, "stderr": stderr, "result": self.RESULT},
            self.VALUES,
        )
        message = result["message"]
        assert result["state"] == "needs-human" and result["ok"] is False
        # Pinned clause by clause, from the surface: the named phase did not
        # complete; stop; report to the user; never do the phase's work by
        # hand; an options entry goes back only after the user picks one.
        assert message.startswith("Stop here")
        assert _filled(text["phase_incomplete"], phase="review-plan") in message
        assert text["error_unknown"] in message
        assert self._rule_tail(text) in message
        assert mode_table.NEEDS_HUMAN_WORK_SENTENCE in message
        assert "only after the user has picked one" in message
        # No clause claimed that does not hold.
        assert text["phase_unknown"] not in message
        assert text["phase_unnamed"] not in message
        assert _filled(text["review_completed"], phase="review-plan") not in message

    def test_a_dead_worker_seen_through_the_poll_names_the_launched_mode(
        self, built_package
    ):
        """``result.phase`` is null on this path: the poll's result line is
        ``status``'s own. The message names the launched phase and never
        attributes the poll's."""
        text = self._text()
        poll_line = {
            "mode": "status", "phase": None, "state": "needs-human", "exit": 3,
            "artifacts": [], "next": None,
        }
        result = _terminal(
            built_package,
            {"stdout": "run RID-1 failed\n", "result": poll_line},
            {**self.VALUES, "extraFlags": ["--run-id", "RID-1"]},
        )
        message = result["message"]
        assert _filled(text["phase_incomplete"], phase="review-plan") in message
        assert "`status`" not in message
        assert text["phase_unknown"] not in message
        assert text["phase_unnamed"] not in message

    def test_a_payload_with_no_phase_degrades_to_the_generic_rule(
        self, built_package
    ):
        """``init`` owns no phase and its payload names none: the message
        keeps the stop rule and names nothing false."""
        text = self._text()
        payload = {
            "mode": "init", "phase": None, "state": "needs-human", "exit": 3,
            "artifacts": [], "next": None,
        }
        result = _terminal(
            built_package,
            {"stdout": "Choose a provider set:\n", "result": payload},
            {"word": "init", "plan": "", "question": "", "extraFlags": []},
        )
        message = result["message"]
        assert text["phase_unnamed"] in message
        assert self._rule_tail(text) in message
        for phase in mode_table.phase_names():
            assert f"`{phase}`" not in message, f"{phase} named falsely"
        assert "did not complete" not in message

    def test_a_completed_review_held_on_high_asks_for_a_decision(
        self, built_package
    ):
        """``review-code --fail-on-high`` is exit 3 *after* completing: the
        message asks for a decision and never claims an unfinished phase."""
        text = self._text()
        gate = pkg_build.cli_surface()["dispatcher"]["review_gate"]
        payload = {
            "mode": gate["mode"], "phase": mode_table.phase_for(gate["mode"]),
            "state": "needs-human", "exit": 3, "artifacts": ["review.md"],
            "next": None, "high_priority_groups": {"count": 2},
        }
        result = _terminal(
            built_package,
            {"stdout": "[HIGH_PRIORITY_ISSUES] 2\n", "result": payload},
            {"word": gate["mode"], "plan": "p.md", "question": "",
             "extraFlags": [gate["flag"]]},
        )
        message = result["message"]
        expected = _filled(text["review_completed"], phase=payload["phase"])
        assert expected in message
        assert "did not complete" not in message
        assert self._rule_tail(text) in message
        # Through the alias too: the launch word is what is resolved.
        alias = next(
            word for word, target in mode_table.ALIASES.items()
            if target == gate["mode"]
        )
        via_alias = _terminal(
            built_package,
            {"stdout": "", "result": payload},
            {"word": alias, "plan": "p.md", "question": "",
             "extraFlags": [gate["flag"]]},
        )
        assert expected in via_alias["message"]
        # Without the flag the same mode is an ordinary unfinished phase.
        plain = _terminal(
            built_package,
            {"stdout": "", "result": payload},
            {"word": gate["mode"], "plan": "p.md", "question": "",
             "extraFlags": []},
        )
        assert _filled(text["phase_incomplete"], phase=payload["phase"]) in (
            plain["message"]
        )

    def test_fail_on_high_does_not_claim_a_refused_review_completed(
        self, built_package
    ):
        text = self._text()
        gate = pkg_build.cli_surface()["dispatcher"]["review_gate"]
        phase = mode_table.phase_for(gate["mode"])
        payload = {
            "mode": gate["mode"], "phase": phase,
            "state": "needs-human", "exit": 3, "artifacts": [], "next": None,
        }
        result = _terminal(
            built_package,
            {"stdout": "ERROR: runner authentication failed\n", "result": payload},
            {"word": gate["mode"], "plan": "p.md", "question": "",
             "extraFlags": [gate["flag"]]},
        )
        assert _filled(text["phase_incomplete"], phase=phase) in result["message"]
        assert _filled(text["review_completed"], phase=phase) not in result["message"]

    def test_an_unparsable_result_line_names_no_phase_and_quotes_redacted_text(
        self, built_package
    ):
        """No result parsed, so nothing names the phase; the last printed line
        is quoted from the *redacted* output, never from the raw stream."""
        text = self._text()
        command = (
            "uv run --frozen --no-dev --project /s -- python /s/multi_llm.py "
            "init"
        )
        raw_line = "MULTI_LLM_RESULT: {not json " + command
        result = _terminal(
            built_package,
            {
                "stdout": f"Choose:\n  1) {command}\n{raw_line}\n",
                "result": None,
                "resultRaw": raw_line,
            },
            self.VALUES,
        )
        message = result["message"]
        assert text["phase_unknown"] in message
        for phase in mode_table.phase_names():
            assert f"`{phase}`" not in message, f"{phase} named falsely"
        assert "did not complete" not in message
        assert text["error_unknown"] not in message
        # The quoted line is the redacted one: the pointer, not the command.
        assert "uv run" not in message
        assert "multi_llm.py" not in message
        redacted_last = result["output"].rstrip("\n").split("\n")[-1]
        assert redacted_last in message
        assert "`log`" in message
        assert self._rule_tail(text) in message

    def test_no_result_line_and_nothing_printed_points_at_the_log(
        self, built_package
    ):
        """The run left no diagnosis, which is itself what to report."""
        text = self._text()
        result = _terminal(
            built_package,
            {"stdout": "", "stderr": "", "result": None, "resultRaw": None},
            self.VALUES,
        )
        message = result["message"]
        assert text["phase_unknown"] in message
        assert text["error_unknown"] in message
        assert text["error_known"].split("{error}")[0].strip() not in message
        for phase in mode_table.phase_names():
            assert f"`{phase}`" not in message, f"{phase} named falsely"
        assert "did not complete" not in message
        assert "`log`" in message and "`argv`" in message
        assert "uv run" not in message
        assert self._rule_tail(text) in message

    def test_stderr_stands_in_when_output_is_empty(self, built_package):
        """With no result and no stdout, the last stderr line is quoted."""
        text = self._text()
        result = _terminal(
            built_package,
            {"stdout": "", "stderr": "Killed\nworker died: SIGKILL\n",
             "result": None},
            self.VALUES,
        )
        assert _filled(
            text["error_known"], error='"worker died: SIGKILL"'
        ) in result["message"]

    def test_the_message_is_the_surface_and_nothing_else(self, built_package):
        """Every sentence in the assembled message traces to a surface clause."""
        text = self._text()
        result = _terminal(
            built_package,
            {"stdout": "x\n", "result": self.RESULT},
            self.VALUES,
        )
        expected = _filled(
            text["template"],
            phase=_filled(text["phase_incomplete"], phase="review-plan"),
            error=text["error_unknown"],
        )
        assert result["message"] == expected


class TestExecuteStateMachine:
    @pytest.mark.parametrize("flag", ["--dry-run", "--dry-run-subagents", "--consolidate-dry-run"])
    def test_a_foreground_preview_returns_without_polling(self, built_package, uv_stub, flag):
        launch = {"exit": 0, "stdout": [
            "Preview: nothing applied",
            'MULTI_LLM_RESULT: {"mode":"apply-suggestions","state":"done","exit":0,'
            '"artifacts":[],"next":null,"notice":"No changes applied."}',
        ]}
        result, calls = uv_stub.run(built_package,
            {"mode": "apply-suggestions", "plan": "p.md", "question": "", "extra_flags": [flag]},
            [launch])
        assert result["ok"] is True and result["exit"] == 0
        assert result["result"]["notice"] == "No changes applied."
        assert "Preview: nothing applied" in result["output"]
        assert not result.get("run_id") and not result.get("abort_command")
        assert len(calls) == 1

    @pytest.mark.parametrize("extra", [[], ["--dry-runner"], ["--focus=--dry-run"]])
    def test_only_an_explicit_preview_can_finish_without_a_banner(self, built_package, uv_stub, extra):
        launch = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,"next":null}',
        ]}
        result, calls = uv_stub.run(built_package,
            {"mode":"review-plan", "plan":"p.md", "question":"", "extra_flags":extra}, [launch])
        assert result["ok"] is False and len(calls) == 1

    def test_a_preview_still_needs_a_structured_result(self, built_package, uv_stub):
        result, calls = uv_stub.run(built_package,
            {"mode":"review-plan", "plan":"p.md", "question":"", "extra_flags":["--dry-run"]},
            [{"exit":0, "stdout":["Preview"]}])
        assert result["ok"] is False and len(calls) == 1
        assert "MULTI_LLM_RESULT" in result["message"]

    def test_a_preview_with_a_banner_is_polled(self, built_package, uv_stub):
        launch = {"exit":0, "stdout":["run_id: RID-PREVIEW", "log: /tmp/preview.log",
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        done = {"exit":0, "stdout":['MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        result, calls = uv_stub.run(built_package,
            {"mode":"review-plan", "plan":"p.md", "question":"", "extra_flags":["--dry-run-subagents"]},
            [launch, done])
        assert result["ok"] is True and result["run_id"] == "RID-PREVIEW"
        assert len(calls) == 2

    @pytest.mark.parametrize("payload", [
        {"next": "uv run -- python multi_llm.py status p.md --view run --wait"},
        {"state": "running"},
    ])
    def test_a_preview_does_not_accept_a_bannerless_launch_handshake(self, built_package, uv_stub, payload):
        body = {"state":"done", "exit":0, "next":None, **payload}
        result, calls = uv_stub.run(built_package,
            {"mode":"review-plan", "plan":"p.md", "question":"", "extra_flags":["--dry-run-subagents"]},
            [{"exit":0, "stdout":["MULTI_LLM_RESULT: "+json.dumps(body)]}])
        assert result["ok"] is False and len(calls) == 1
        assert "no run_id" in result["message"]

    def test_run_id_comes_from_the_banner(self, built_package, uv_stub):
        """A non-``ask`` launch still yields a poll argv pinned to the banner id.

        The ``MULTI_LLM_RESULT`` payload has **no ``run_id`` key at all**, and the
        launch's ``next`` carries ``--run-id`` only for ``ask`` runs — so the id
        is parsed off the banner. It is never re-derived by listing the phase dir
        or taking "the newest run", because a concurrent run under the same plan
        would then be adopted, polled and, worse, aborted on cancellation.
        """
        launch = {
            "exit": 0,
            "stdout": [
                "=== DETACHED RUN STARTED ===",
                "run_id: RID-42",
                "pid: 1234",
                "log: /tmp/run.log",
                # Deliberately carries no --run-id, as a non-ask launch does not.
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":[],"next":"uv run -- python multi_llm.py status p.md '
                '--view run --wait"}',
            ],
        }
        done = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":["out.md"],"next":null}'
            ],
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, done, done],
        )
        assert result["run_id"] == "RID-42"
        poll = _dispatcher_argv(calls[1])
        assert "--run-id" in poll and poll[poll.index("--run-id") + 1] == "RID-42"
        assert poll[0] == "status" and "--wait" in poll and "--view" in poll
        # `--wait` is a store_true and the plugin still passes the bare flag.
        # What it *means* is no longer a fixed default — the dispatcher resolves
        # it from `progress.poll_s` and clamps that against this host's ceiling —
        # and `test_the_poll_argv_is_the_bare_wait_flag` is where that contract
        # is pinned rather than commented.
        assert "--timeout" not in poll

    def test_launch_result_is_not_the_answer(self, built_package, uv_stub):
        """The launch's ``MULTI_LLM_RESULT`` is a handshake, not the answer.

        It says ``state: done``, ``exit: 0`` — returning it would report "done"
        for a fan-out that has not started work. The terminal payload is the
        final poll's.
        """
        launch = {
            "exit": 0,
            "stdout": [
                "run_id: RID-1",
                "log: /tmp/a.log",
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":["LAUNCH-ARTIFACT"],"next":null}',
            ],
        }
        final = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":["REAL-ARTIFACT"],"next":null}'
            ],
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, final, final],
        )
        assert result["artifacts"] == ["REAL-ARTIFACT"]
        assert "LAUNCH-ARTIFACT" not in json.dumps(result["artifacts"])
        assert result["launch_state"] == "done"
        assert len(calls) >= 2

    def test_argv_names_the_launch_never_the_poll(self, built_package, uv_stub):
        """Codex racing re-run 5: a host told the user the internal
        ``status … --wait --run-id`` poll was "the dispatcher's final argv",
        because the result's ``argv`` — which the needs-human message says to
        report as what was being run — was the terminal poll's (fix round 14).
        """
        launch = {
            "exit": 0,
            "stdout": [
                "run_id: RID-1",
                "log: /tmp/a.log",
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":[],"next":null}',
            ],
        }
        final = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":[],"next":null}'
            ],
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, final, final],
        )
        assert result["argv"][1:] == calls[0]
        assert "review-plan" in result["argv"] and "--detach" in result["argv"]
        assert "--wait" not in result["argv"]
        assert "--run-id" not in result["argv"]

    def test_a_mechanical_next_is_launched_claimed_and_polled_too(
        self, built_package, uv_stub
    ):
        """A ``--reaggregate`` continuation goes through the whole machine.

        ``composeDispatcherArgv`` appends ``--detach`` to every
        ``supports_detach`` mode, and a mechanical continuation always resolves
        to one — so a continuation dispatched with a single spawn hands back the
        *launcher's* handshake (``state: done``, exit 0) while a brand-new worker
        runs with nobody reading it. That is the failure
        ``test_launch_result_is_not_the_answer`` pins for the first launch, one
        cycle later, and it is strictly worse: `execute` would report `done` for
        a re-aggregate that had not started, never poll it, and — on a later
        budget or cap abort — stop the run that had already **finished** while
        the live one spent provider budget unread.

        So the continuation is launched, its banner's run id is adopted, and it
        is polled to its own terminal result. Salvage and the native-marker path
        both emit ``--reaggregate`` as ``next``, which is what makes this
        reachable rather than theoretical.
        """
        reaggregate = "uv run -- python multi_llm.py review-plan p.md --reaggregate"
        launch_one = {
            "exit": 0,
            "stdout": [
                "run_id: RID-1",
                "log: /tmp/one.log",
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":["LAUNCH-1"],"next":null}',
            ],
        }
        phase_one = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":["PHASE-1"],"next":' + json.dumps(reaggregate) + "}"
            ],
        }
        launch_two = {
            "exit": 0,
            "stdout": [
                "run_id: RID-2",
                "log: /tmp/two.log",
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":["LAUNCH-2"],"next":null}',
            ],
        }
        phase_two = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                '"artifacts":["PHASE-2"],"next":null}'
            ],
        }
        args = {"mode": "review-plan", "plan": "p.md", "question": "",
                "extra_flags": []}

        result, calls = uv_stub.run(
            built_package, args, [launch_one, phase_one, launch_two, phase_two]
        )
        dispatches = [
            _dispatcher_argv(call) for call in calls
            if "instructions" not in _dispatcher_argv(call)
        ]
        # Four, not two: the continuation is a launch **and** a poll of its own.
        assert len(dispatches) == 4, dispatches
        continuation = dispatches[2]
        assert continuation[0] == "review-plan"
        assert "--reaggregate" in continuation
        # The flag that makes a single spawn the wrong shape is present here,
        # which is precisely why the poll below has to exist.
        assert "--detach" in continuation

        # Each poll is pinned to the run its own launch claimed — never to the
        # first one, and never to "the newest run".
        pinned = [
            argv[argv.index("--run-id") + 1]
            for argv in dispatches if "--run-id" in argv
        ]
        assert pinned == ["RID-1", "RID-2"]

        # The answer is the continuation's terminal poll: not its launcher's
        # handshake, and not the phase that spawned it.
        assert result["artifacts"] == ["PHASE-2"]
        assert result["continuations"] == 1
        # And the report names the run that was actually in flight last.
        assert result["run_id"] == "RID-2"
        assert result["log"] == "/tmp/two.log"

    def test_the_continuation_cap_aborts_the_run_it_is_watching(
        self, built_package, uv_stub
    ):
        """Cap exhaustion stops the *continuation's* run, not the first launch.

        Every cycle claims a new detached run, so the run a cap abort must reach
        is the last one claimed. Aborting ``RID-1`` here would signal a run that
        finished cycles ago and leave the live one spending provider budget with
        nobody reading it.
        """
        reaggregate = "uv run -- python multi_llm.py review-plan p.md --reaggregate"
        payload = (
            'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
            '"artifacts":["a"],"next":' + json.dumps(reaggregate) + "}"
        )
        launch_one = {"exit": 0, "stdout": ["run_id: RID-1", "log: /tmp/one.log",
                                            payload]}
        phase_one = {"exit": 0, "stdout": [payload]}
        launch_two = {"exit": 0, "stdout": ["run_id: RID-2", "log: /tmp/two.log",
                                            payload]}
        phase_two = {"exit": 0, "stdout": [payload]}
        # What a confirmed stop actually looks like on the wire: `_run_abort`
        # prints its human line and the dispatcher ends the invocation with the
        # terminal result line. Both are required — the exit code alone is not
        # the dispatcher's own verdict, so a stub without the result line would
        # be scripting an *unconfirmed* abort.
        aborted = {
            "exit": 0,
            "stdout": [
                "aborted review-plan run RID-2 (process group terminated)",
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":[],"next":null}',
            ],
        }

        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "",
             "extra_flags": []},
            [launch_one, phase_one, launch_two, phase_two, aborted],
            extra_env={"MLLM_TEST_NEXT_CAP": "1"},
        )
        assert result["state"] == "needs-human" and result["ok"] is False
        assert result["run_id"] == "RID-2"
        assert result["log"] == "/tmp/two.log"
        assert result["abort_dispatched"] is True
        abort = [
            argv for argv in (_dispatcher_argv(call) for call in calls)
            if "--abort" in argv
        ]
        assert len(abort) == 1, abort
        assert abort[0][abort[0].index("--run-id") + 1] == "RID-2"
        # The abort tool call handed back names the same run.
        assert result["abort_command"]["args"]["extra_flags"][-1] == "RID-2"

    def test_poll_loop_exit_map(self, built_package, uv_stub):
        """2,2,0 → done and exactly two re-invocations; 2,3 → needs-human; 1 →
        error.

        Exit 2's ambiguity is the trap worth naming: "still running" and "no run
        recorded" are the same code **by design**, because 0 would read as
        finished. The ``--run-id`` pin is what distinguishes them — a loop that
        adopted "the newest run" would poll a stranger *successfully*, which is
        the worse failure.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: RID", "log: /tmp/l.log",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        running = {"exit": 2, "stdout": [
            'MULTI_LLM_RESULT: {"state":"nothing-to-do","exit":2,"next":null}']}
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["a"],'
            '"next":null}']}
        failed = {"exit": 3, "stdout": ["the run failed"], "stderr": ["trace"]}
        broken = {"exit": 1, "stdout": [], "stderr": ["status: bad arguments"]}
        args = {"mode": "review-plan", "plan": "p.md", "question": "",
                "extra_flags": []}

        result, calls = uv_stub.run(
            built_package, args, [launch, running, running, done]
        )
        assert result["state"] == "done" and result["ok"] is True
        # The launch, then exactly three polls: two non-terminal, one terminal.
        # The instructions fetch is a separate contract with its own row, so it
        # is excluded rather than counted.
        dispatches = [
            call for call in calls
            if "instructions" not in _dispatcher_argv(call)
        ]
        assert len(dispatches) == 4, [c[-4:] for c in dispatches]

        result, calls = uv_stub.run(built_package, args, [launch, running, failed])
        assert result["state"] == "needs-human" and result["ok"] is False
        assert "the run failed" in result["output"]
        assert "trace" in result["stderr"]

        result, calls = uv_stub.run(built_package, args, [launch, broken])
        assert result["state"] == "error"
        # `status` failing is never a statement about the run: the claimed run is
        # still alive, so the result carries what a human needs to stop it.
        assert result["run_id"] == "RID"
        assert result["log"] == "/tmp/l.log"
        assert result["abort_command"]["tool"] == "multi_llm"
        # The EXPLICIT `status … --abort` spelling, from the generated table —
        # not the `abort` alias. Both are legal and they are the same run, but
        # the plugin holds no mode word of its own to spell the alias with.
        spelling = pkg_build.cli_surface()["dispatcher"]["abort"]
        assert result["abort_command"]["args"]["mode"] == spelling[0]
        assert spelling[1] in result["abort_command"]["args"]["extra_flags"]

    def test_a_live_reattach_polls_instead_of_returning_exit_2(
        self, built_package, uv_stub
    ):
        """`status --view run --wait` on a live run polls to a terminal state.

        `status` declares ``supports_detach`` false, so a re-attach takes the
        foreground branch — and a view of a run still in flight exits 2. Handing
        that straight back ends the call after a single wait interval and reports
        an unfinished run as ``ok: true``, which tells a model the fan-out
        succeeded. So a **caller-pinned** view of a live run enters the same
        bounded loop a launch does, pinned to the id the *dispatcher* named
        rather than the prefix the caller typed.

        Adopted is not claimed, though: this call did not start that run, so
        exhausting the bound reports the orphan and leaves it alive. Killing a
        paid fan-out some other call launched is not what abandoning a watch
        asks for.
        """
        # The re-attach itself: exit 2, and a `next` that is the dispatcher
        # saying "this run is alive; poll it again with this" — carrying the
        # WHOLE id, where the caller pinned only a unique prefix.
        live = {
            "exit": 2,
            "stdout": [
                "log: /tmp/r.log",
                'MULTI_LLM_RESULT: {"mode":"status","state":"nothing-to-do",'
                '"exit":2,"artifacts":[],"next":"uv run -- python multi_llm.py '
                'status p.md --view run --wait --run-id RID-77"}',
            ],
        }
        done = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":["out.md"],"next":null}'
            ],
        }
        watch = {
            "mode": "status", "plan": "p.md", "question": "",
            "extra_flags": ["--view", "run", "--wait", "--run-id", "RID"],
        }

        result, calls = uv_stub.run(built_package, watch, [live, live, done])
        assert result["state"] == "done" and result["ok"] is True
        assert result["run_id"] == "RID-77"
        assert result["log"] == "/tmp/r.log"
        dispatches = [
            _dispatcher_argv(call) for call in calls
            if "instructions" not in _dispatcher_argv(call)
        ]
        # The re-attach, then two polls: one non-terminal, one terminal. Exit 2
        # is not the answer it once was.
        assert len(dispatches) == 3, dispatches
        poll = dispatches[1]
        assert poll[0] == "status" and "--wait" in poll
        assert poll[poll.index("--run-id") + 1] == "RID-77"

        # Abandoning the watch leaves the run alone: no abort is dispatched, and
        # the result still names the run, its log and the abort as a tool call.
        result, calls = uv_stub.run(
            built_package, watch, [live, done],
            extra_env={"MLLM_TEST_POLL_BUDGET_MS": "1"},
        )
        assert result["state"] == "needs-human" and result["ok"] is False
        assert result["run_id"] == "RID-77"
        assert result["abort_dispatched"] is False
        assert result["abort_command"]["args"]["extra_flags"][-1] == "RID-77"
        assert not [
            call for call in calls if "--abort" in _dispatcher_argv(call)
        ], "a watch this call never claimed was aborted"

    def test_terminal_status_queries_stay_terminal(self, built_package, uv_stub):
        """Everything that is not a live pinned view still returns on one child.

        An abort, a view of a run already finished, and an exit-2 snapshot that
        named no run at all: exit 2 means "no such run in view" just as often as
        it means "still running", and what separates them is the `next` the
        dispatcher records — never the exit code. A loop entered on the empty
        case would poll nothing to the budget and then report a run that does
        not exist.
        """
        finished = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":[],"next":null}'
            ],
        }
        # Exit 2 with no follow-up: `run_status.main` records one ONLY for a
        # non-empty, non-terminal view, so a bare 2 is an empty view.
        empty = {
            "exit": 2,
            "stdout": [
                'MULTI_LLM_RESULT: {"mode":"status","state":"nothing-to-do",'
                '"exit":2,"artifacts":[],"next":null}'
            ],
        }
        rows = [
            ({"mode": "status", "plan": "p.md", "question": "",
              "extra_flags": ["--abort", "--run-id", "RID-77"]}, finished),
            ({"mode": "status", "plan": "p.md", "question": "",
              "extra_flags": ["--view", "run", "--run-id", "RID-77"]}, finished),
            ({"mode": "status", "plan": "p.md", "question": "",
              "extra_flags": ["--view", "run", "--wait", "--run-id", "RID-77"]},
             empty),
            # No pin at all: a plan holding several live runs records a follow-up
            # for whichever phase dir sorted first, and polling — then reporting
            # — a run nobody asked about is the adoption the launch path refuses.
            ({"mode": "status", "plan": "p.md", "question": "",
              "extra_flags": ["--view", "run", "--wait"]},
             {"exit": 2, "stdout": [
                 'MULTI_LLM_RESULT: {"mode":"status","state":"nothing-to-do",'
                 '"exit":2,"artifacts":[],"next":"uv run -- python multi_llm.py '
                 'status p.md --view run --wait --run-id STRANGER"}']}),
        ]
        for args, step in rows:
            _, calls = uv_stub.run(built_package, args, [step, step, step])
            dispatches = [
                call for call in calls
                if "instructions" not in _dispatcher_argv(call)
            ]
            assert len(dispatches) == 1, (args["extra_flags"], dispatches)

    def test_budget_exhaustion_aborts_the_claimed_run(self, built_package, uv_stub):
        """The bound aborts what it claimed; it never silently gives up.

        A tool that merely stops polling leaves a fan-out spending paid provider
        budget with nobody left to read the result. ``detach.launch()``
        daemonises a worker that outlives both the launcher and the session, and
        the banner says so verbatim on every launch.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: RID-9", "log: /tmp/x.log",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        # A 1 ms budget is spent by the time the launch returns, so the second
        # child is the abort itself and never a poll. It is scripted as the real
        # one behaves on a confirmed stop: `_run_abort`'s human line plus the
        # dispatcher's terminal result line. Both are required — an exit code
        # alone is not the dispatcher's own verdict, so a stub without the
        # result line would be scripting an *unconfirmed* abort.
        aborted = {
            "exit": 0,
            "stdout": [
                "aborted review-plan run RID-9 (process group terminated)",
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":[],"next":null}',
            ],
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, aborted],
            extra_env={"MLLM_TEST_POLL_BUDGET_MS": "1"},
        )
        assert result["state"] == "needs-human"
        assert result["run_id"] == "RID-9"
        assert result["log"] == "/tmp/x.log"
        # `status <plan> --abort --run-id <id>` is the documented ONLY kill path:
        # identity probe, process-group SIGTERM, then SIGKILL after a grace. The
        # plugin never signals the worker pid itself — the worker is not its
        # child and the pid may have been recycled.
        abort_calls = [
            _dispatcher_argv(call) for call in calls
            if "--abort" in _dispatcher_argv(call)
        ]
        assert abort_calls, f"no abort was dispatched: {[c[-6:] for c in calls]}"
        abort = abort_calls[0]
        assert abort[0] == "status"
        assert abort[abort.index("--run-id") + 1] == "RID-9"
        assert result["abort_dispatched"] is True

    def test_the_budget_interrupts_a_hung_poll_child(self, built_package, uv_stub):
        """The budget bounds *time*, not iterations.

        Checking the deadline and then awaiting an unbounded child makes the
        six-hour backstop a bound on how many polls are started, never on how
        long the call takes: one `uv` that never starts moving — or a status
        child whose python grandchild still holds stdout open — blocks past the
        deadline and never lets the loop reach it again. The remaining budget is
        passed into the child, and a child killed on it takes the budget's exit
        rather than being reported as the run's terminal answer: it has no exit
        code of its own, and `null` is not `nothing_to_do`.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: RID-H", "log: /tmp/h.log",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        # The hang: no output at all, and far longer than the budget below. A
        # poll that ran to completion would exit 0 with no result line, which
        # the loop reads as terminal — so an unbounded await fails this row by
        # returning `state: error` thirty seconds late, not by hanging forever.
        hung = {"sleep": 30}
        aborted = {
            "exit": 0,
            "stdout": [
                "aborted review-plan run RID-H (process group terminated)",
                'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
                '"artifacts":[],"next":null}',
            ],
        }
        started = time.monotonic()
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, hung, aborted],
            extra_env={"MLLM_TEST_POLL_BUDGET_MS": "3000"},
        )
        elapsed = time.monotonic() - started
        # The point of the row: the call came back on the budget, not on the
        # child's own schedule.
        assert elapsed < 20, f"the hung poll outlived the budget ({elapsed:.1f}s)"
        assert result["state"] == "needs-human" and result["ok"] is False
        assert "budget" in result["reason"] and "exhausted" in result["reason"]
        assert result["run_id"] == "RID-H"
        # A poll *was* started — otherwise the budget expired before the loop
        # and this row would pass without ever bounding a child.
        dispatches = [_dispatcher_argv(call) for call in calls]
        polls = [
            argv for argv in dispatches
            if argv[0] == "status" and "--abort" not in argv
        ]
        assert polls, f"no poll was started: {dispatches}"
        assert polls[0][polls[0].index("--run-id") + 1] == "RID-H"
        # And the run it claimed is still aborted: a killed poll is the call
        # stopping, never the run stopping.
        aborts = [argv for argv in dispatches if "--abort" in argv]
        assert aborts, f"the killed poll abandoned the claimed run: {dispatches}"
        assert aborts[0][aborts[0].index("--run-id") + 1] == "RID-H"
        assert result["abort_dispatched"] is True

    def test_failed_or_malformed_child_is_a_result(
        self, built_package, uv_stub, tmp_path
    ):
        """ENOENT, a non-zero exit with no result line, and unparseable JSON.

        Each returns a structured error naming the argv and the exit code;
        ``execute`` never throws. A throw here is a silent exit-0 death with a
        0-byte log.
        """
        args = {"mode": "init", "plan": "", "question": "", "extra_flags": []}

        # A non-zero exit carrying no MULTI_LLM_RESULT.
        result, _ = uv_stub.run(
            built_package, args, [{"exit": 1, "stderr": ["Traceback: boom"]}]
        )
        assert result["state"] == "error" and result["ok"] is False
        assert result["exit"] == 1
        assert "Traceback: boom" in result["stderr"]
        assert result["argv"], "the failing argv is not reported"

        # An unparseable result line.
        result, _ = uv_stub.run(
            built_package, args,
            [{"exit": 0, "stdout": ["MULTI_LLM_RESULT: {not json"]}],
        )
        assert result["state"] == "error"
        assert "not valid JSON" in result["message"]

        # A spawn error — a uv the probe accepts and the OS refuses to exec.
        #
        # It has to be a real **file**, because `findUv`'s override branch tests
        # `isFile` and nothing else: pointed at a path that does not exist, the
        # override falls through to PATH and then to the home-relative candidate
        # list, and this row's `HOME` is the developer's own. That is not a
        # hypothetical — it is what this row used to do, quietly spawning the
        # *real* uv against the staged tree, leaving a `.venv` and a
        # `__pycache__` inside the session-scoped `built_package` that `TestPack`
        # then found in the tarball. So the file exists and is unreadable to
        # `exec`, and HOME/PATH are neutered as well so no later change to that
        # branch can silently put the real binary back.
        not_a_binary = tmp_path / "uv-not-executable"
        not_a_binary.write_text("not a binary\n", encoding="utf-8")
        not_a_binary.chmod(0o644)
        outcome = node_json(
            """
            const r = await plugin.execute(
              {mode: "init", plan: "", question: "", extra_flags: []},
              calling("/"), surface,
            )
            emit({state: r.state, message: r.message})
            """,
            built_package,
            env={
                "MULTI_LLM_UV": str(not_a_binary),
                "PATH": str(tmp_path / "no-path"),
                "HOME": str(tmp_path / "no-home"),
            },
        )
        assert outcome["state"] == "error"
        assert "could not start uv" in outcome["message"], (
            "the spawn failure was not reported as a result naming its cause: "
            + outcome["message"]
        )

    def test_the_whole_stream_is_scanned_for_the_result_line(
        self, built_package, uv_stub
    ):
        """A body larger than the retention budget still yields the result.

        The payload is the **last** ``MULTI_LLM_RESULT:`` line and an arbitrarily
        long body can precede it, so a fixed-size tail *read* is not a legal
        implementation — the tail would no longer contain the line the stream
        still does. What is bounded is what is retained, and the truncation is
        marked and taken from the middle, never the end.
        """
        noise = [f"filler line {index} " + "x" * 200 for index in range(1000)]
        result, _ = uv_stub.run(
            built_package,
            {"mode": "init", "plan": "", "question": "", "extra_flags": []},
            [{
                "exit": 0,
                "stdout": noise + [
                    'MULTI_LLM_RESULT: {"state":"done","exit":0,'
                    '"artifacts":["found"],"next":null}'
                ],
            }],
        )
        assert result["ok"] is True
        assert result["artifacts"] == ["found"]
        assert result["stdout_truncated"] is True

    def test_next_is_never_a_shell_command(self, built_package, uv_stub):
        """The result contains no runnable ``uv run`` string, anywhere.

        Handed a shell command, a model's natural move is to run it in bash,
        which bypasses every guard in the plugin — reintroducing exactly the
        improvisation this route exists to remove.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        follow = (
            "uv run --project /skill -- python /skill/multi_llm.py "
            "apply-suggestions /w/p.md --host opencode --yes"
        )
        done = {
            "exit": 0,
            "stdout": [
                'MULTI_LLM_RESULT: ' + json.dumps({
                    "state": "done", "exit": 0, "artifacts": [],
                    "next": follow,
                })
            ],
        }
        result, _ = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, done, done],
        )
        blob = json.dumps(result)
        assert "uv run" not in blob, f"a runnable command survived into the result"
        assert result["next"]["tool"] == "multi_llm"
        assert result["next"]["args"]["mode"] == "apply-suggestions"
        assert result["next"]["args"]["plan"] == "/w/p.md"
        # The flags the plugin composes itself are stripped: the model would be
        # refused for sending them back.
        assert result["next"]["args"]["extra_flags"] == []

    def test_an_escaped_copy_of_next_is_redacted_too(self, built_package, uv_stub):
        """The *escaped* spelling of a command is the same command.

        ``next`` reaches the plugin decoded — ``JSON.parse`` did that — while the
        text it was parsed out of holds it escaped, and a fan-out echoes exactly
        such text: a worker's own ``MULTI_LLM_RESULT:`` line, quoted inside the
        parent's output with a prefix, so it is neither parsed as the payload nor
        dropped as the envelope.

        The two spellings differ only in ``"`` and ``\\``, which is why the
        Windows-path case is the one that leaks: splitting on the decoded form
        alone never touches the escaped copy, and the shape pattern is no
        backstop for it — the pattern's run ends at a quote, so a command whose
        script path sits behind an escaped one is not matched at all and reaches
        the model whole, and runnable.
        """
        follow = (
            'uv run --project "C:\\Program Files\\skill" -- python '
            '"C:\\Program Files\\skill\\multi_llm.py" status "C:\\w\\p.md" '
            "--host opencode --yes"
        )
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {
            "exit": 0,
            "stdout": [
                # A worker's envelope, echoed by the parent: prefixed, so the
                # plugin neither parses it nor filters it out of `output`.
                "[worker] MULTI_LLM_RESULT: " + json.dumps(
                    {"state": "done", "exit": 0, "next": follow}
                ),
                "MULTI_LLM_RESULT: " + json.dumps(
                    {"state": "done", "exit": 0, "artifacts": [], "next": follow}
                ),
            ],
        }
        # The third call is `util instructions`, whose stdout is returned as
        # prose rather than redacted; kept empty so this row grades redaction.
        result, _ = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, done, {"exit": 0, "stdout": []}],
        )
        blob = json.dumps(result)
        assert "uv run" not in blob, "an escaped runnable command survived"
        # The whole span went, not just its head: a match that stopped at the
        # first escaped quote would leave the rest of the command in place.
        assert "Program Files" not in blob
        assert result["next"]["tool"] == "multi_llm"

    def test_an_unparseable_next_is_reported_not_run(self, built_package):
        """Reported, never executed. Never handed to a shell."""
        outcome = node_json(
            """
            emit([
              T.nextAsToolCall("some free text a shell would choke on", surface),
              T.nextAsToolCall(null, surface),
            ])
            """,
            built_package,
        )
        assert outcome[0]["unparseable"] is True
        assert outcome[1] is None

    def test_post_return_abort_is_not_a_cancellation(self, built_package, uv_stub):
        """``signal`` firing ~20 ms after ``execute`` returns changes nothing.

        That signal is the per-call AbortController tearing down, not a
        cancellation. Code treating it as "I was cancelled" mis-fires on **every
        successful call**. The listener is removed before returning, so a late
        signal has nowhere to land: no kill of any child, no abort dispatch, and
        — the half the kill assertions alone do not cover — no spurious error.
        The already-resolved payload is the done result, unchanged.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: R2", "log: /l2",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["ok"],'
            '"next":null}']}
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        outcome = node_json(
            f"""
            const controller = new AbortController()
            const promise = plugin.execute(
              {{mode: "review-plan", plan: "p.md", question: "", extra_flags: []}},
              calling({json.dumps(str(log.parent))}, {{ signal: controller.signal }}), surface,
            )
            const settled = await promise
            controller.abort()               // the ~20 ms teardown
            await new Promise((r) => setTimeout(r, 120))
            emit({{state: settled.state, ok: settled.ok,
                  artifacts: settled.artifacts,
                  keys: Object.keys(settled).sort()}})
            """,
            built_package,
            env={
                **uv_stub.env,
                "STUB_LOG": str(log),
                "STUB_SCRIPT": json.dumps([launch, done, done]),
            },
        )
        assert outcome["state"] == "done" and outcome["ok"] is True
        assert outcome["artifacts"] == ["ok"]
        # No abort dispatch happened after the return, and no SIGKILL was issued
        # off that edge.
        calls = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines() if line
        ]
        assert not any("--abort" in call for call in calls), (
            "the teardown signal reached a process"
        )
        # And nothing was appended to the resolved payload.
        assert "abort_command" not in outcome["keys"]
        assert "reason" not in outcome["keys"]

    def test_abort_mid_execute_aborts_the_claimed_run(self, built_package, uv_stub):
        """A genuine abort mid-poll stops polling and aborts what it claimed.

        The run id comes from the launch record and is never re-derived, so a
        concurrent run under the same plan is untouched.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: CLAIMED", "log: /l3",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        running = {"exit": 2, "stdout": []}
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        # Aborted once the first poll (the second child) has started: by then
        # the launch record, and the run id in it, has certainly been read.
        outcome = node_json(
            _abort_after_call(log, 2, 250) + f"""
            emit(await plugin.execute(
              {{mode: "review-plan", plan: "p.md", question: "", extra_flags: []}},
              calling({json.dumps(str(log.parent))}, {{ signal: controller.signal }}), surface,
            ))
            """,
            built_package,
            env={
                **uv_stub.env,
                "STUB_LOG": str(log),
                "STUB_SCRIPT": json.dumps([launch, running]),
            },
        )
        assert outcome["state"] == "needs-human"
        assert outcome["run_id"] == "CLAIMED"
        calls = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines() if line
        ]
        aborts = [call for call in calls if "--abort" in call]
        assert aborts, "a claimed run was abandoned rather than aborted"
        assert "CLAIMED" in aborts[0]

    def test_unloading_the_plugin_leaves_the_run_going(self, built_package, uv_stub):
        """A config reload ends the watch, never the run.

        OpenCode keeps the call open across the reload and gives its result to
        the model (measured on 2.6.7), so the answer is the call that watches the
        same run, which the plugin's new instance takes. No abort is dispatched.
        """
        live = _fanout("fan-out", 1, 1, 3, a="done", b="running", c="queued")
        result, calls, _ = uv_stub.relay(
            built_package, RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, live), {**_poll(2, live), "sleep": 30}],
            abort_on_call=3, signal="disposed",
        )
        surface = pkg_build.cli_surface()
        assert len(calls) == 3, "something was dispatched after the unload"
        assert not any("--abort" in call for call in calls)
        assert result["state"] == cli_common.STATE_RUNNING and result["ok"] is True
        assert result["exit"] == cli_common.EXIT_NOTHING_TO_DO
        assert result["run_id"] == "RID-P" and result["log"] == "/tmp/relay.log"
        word, *flags = surface["dispatcher"]["poll"]
        assert result["next"]["tool"] == surface["tool_name"]
        assert result["next"]["args"] == {
            "mode": word, "plan": "p.md", "question": "",
            "extra_flags": [*flags, surface["dispatcher"]["run_id_option"], "RID-P"],
        }
        assert "instructions" not in result

    @pytest.mark.parametrize("first, aborts", [("signal", True), ("disposed", False)])
    def test_whichever_of_the_two_fired_first_decides(
        self, built_package, uv_stub, first, aborts
    ):
        """Both fire when the server ends: a stopping one unloads its plugins and
        then aborts their calls in the same instant, an interrupted ``opencode
        run`` the other way round (measured on 2.6.7)."""
        log = uv_stub.log_path
        script = log.parent / "both.json"
        script.write_text(json.dumps(
            [RELAY_LAUNCH, {**_poll(2), "sleep": 30}, RELAY_ABORTED]), encoding="utf-8")
        log.write_text("", encoding="utf-8")
        outcome = node_json(
            _abort_after_call(log, 2, 250) + f"""
            const both = {{ signal: new AbortController(), disposed: new AbortController() }}
            controller.signal.addEventListener("abort", () => {{
              for (const name of {json.dumps(
                  [first, "disposed" if first == "signal" else "signal"])}) {{
                both[name].abort(name === "disposed" ? T.UNLOADED : undefined)
              }}
            }})
            emit(await plugin.execute({json.dumps(RELAY_ARGS)},
              calling({json.dumps(str(log.parent))},
                {{ signal: both.signal.signal, disposed: both.disposed.signal }}),
              surface))
            """,
            built_package,
            env={**uv_stub.env, "STUB_LOG": str(log), "STUB_SCRIPT_FILE": str(script)},
        )
        assert ("--abort" in log.read_text(encoding="utf-8")) is aborts
        assert outcome["state"] == (
            "needs-human" if aborts else cli_common.STATE_RUNNING)

    @pytest.mark.parametrize("signal", ["signal", "disposed"])
    @pytest.mark.parametrize(
        "when", ["before", "while the session is read", "while asked", "as it is allowed"])
    def test_a_stopped_call_starts_nothing(self, built_package, uv_stub, when, signal):
        """Cancelled, or its plugin instance unloaded, before the first launch.

        The two read differently: an unloaded instance's call is sent again.
        """
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        outcome = node_json(
            f"""
            const when = {json.dumps(when)}
            const controller = new AbortController()
            const stop = () => controller.abort(
              {json.dumps(signal)} === "disposed" ? T.UNLOADED : undefined)
            if (when === "before") stop()
            const asked = []
            const outcome = await plugin.execute({json.dumps(RELAY_ARGS)},
              calling({json.dumps(str(log.parent))}, {{
                {signal}: controller.signal,
                facts: async () => {{
                  if (when === "while the session is read") stop()
                  return {{ anchor: {json.dumps(str(log.parent))}, model: null }}
                }},
                authorize: () => {{
                  asked.push(1)
                  stop()
                  // A question nobody answers: the stop ends the wait.
                  return when === "while asked" ? new Promise(() => {{}}) : undefined
                }},
              }}), surface)
            emit({{ outcome, asked: asked.length }})
            """,
            built_package, env={**uv_stub.env, "STUB_LOG": str(log)},
        )
        result = outcome["outcome"]
        assert log.read_text(encoding="utf-8") == "", "a child was started"
        assert outcome["asked"] == (1 if when in ("while asked", "as it is allowed") else 0)
        assert result["ok"] is False and "run_id" not in result
        if signal == "signal":
            assert result["reason"] == "the call was cancelled"
        else:
            assert result["reason"] == "the plugin instance was unloaded"
            assert "nothing was run" in result["message"]
            assert "Send the call again" in result["message"]
            # Which says there is no command to give, beside a message giving one.
            assert "no_command_reason" not in result

    @pytest.mark.parametrize("path", [
        "allowed", "refused", "threw", "unanswered-signal", "unanswered-disposed",
        "launch-cancelled", "unloaded"])
    def test_no_listener_outlives_the_call(self, built_package, uv_stub, path):
        """``disposed`` lives as long as the plugin, so a listener left on it by
        each call is a leak; ``signal`` gets the same check."""
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        script = log.parent / "listeners.json"
        launch = {**RELAY_LAUNCH, "sleep": 1} if path == "launch-cancelled" else RELAY_LAUNCH
        script.write_text(json.dumps(
            [launch, {**_poll(2), "sleep": 30} if path == "unloaded" else _DONE, _DONE]),
            encoding="utf-8")
        stops = {"launch-cancelled": ("signal", 1), "unloaded": ("disposed", 2)}
        name, call = stops.get(path, (None, 0))
        fire = "" if name is None else _abort_after_call(log, call, 250) + f"""
            controller.signal.addEventListener("abort", () =>
              stops.{name}.abort({json.dumps(name)} === "disposed" ? T.UNLOADED : undefined))
            """
        left = node_json(
            f"""
            const {{ getEventListeners }} = await import("node:events")
            const stops = {{ signal: new AbortController(), disposed: new AbortController() }}
            {fire}
            const path = {json.dumps(path)}
            await plugin.execute({json.dumps(RELAY_ARGS)},
              calling({json.dumps(str(log.parent))}, {{
                signal: stops.signal.signal, disposed: stops.disposed.signal,
                authorize: () => {{
                  if (path === "threw") throw new Error("no")
                  if (path === "refused") return Promise.reject(new Error("no"))
                  if (path.startsWith("unanswered")) {{
                    stops[path.split("-")[1]].abort()
                    return new Promise(() => {{}})
                  }}
                }},
              }}), surface)
            emit(["signal", "disposed"].map(
              (name) => getEventListeners(stops[name].signal, "abort").length))
            """,
            built_package,
            env={**uv_stub.env, "STUB_LOG": str(log), "STUB_SCRIPT_FILE": str(script)},
        )
        assert left == [0, 0]

    def test_an_unload_during_the_launch_still_reports_how_it_ended(
        self, built_package, uv_stub
    ):
        """The launch finished without a run: its stop and the command that
        resumes it are the answer, reload or not. Only the instructions, which
        the call a ``next`` hands back brings itself, are left out."""
        stopped = {"exit": 3, "before": 1, "stdout": [
            'MULTI_LLM_RESULT: {"mode":"review-plan","phase":"review-plan",'
            '"state":"needs-human","exit":3,"artifacts":[],"next":null,"error":"stopped"}']}
        result, calls, _ = uv_stub.relay(
            built_package, RELAY_ARGS, [stopped], abort_on_call=1, signal="disposed")
        assert len(calls) == 1 and result["exit"] == 3
        assert result["resume_command"]
        owed = {"exit": 2, "before": 1, "stdout": [
            'MULTI_LLM_RESULT: {"mode":"review-plan","state":"nothing-to-do","exit":2,'
            '"artifacts":[],"next":"uv run -- python multi_llm.py status p.md --wait"}']}
        result, calls, _ = uv_stub.relay(
            built_package, RELAY_ARGS, [owed], abort_on_call=1, signal="disposed")
        assert len(calls) == 1 and result["next"]["args"]["mode"] == "status"
        assert "instructions" not in result and "instructions_error" not in result

    def test_no_child_is_spawned_for_a_signal_that_already_fired(
        self, built_package, uv_stub
    ):
        """The one gate every launch passes, whatever loop it came from."""
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        child = node_json(
            """
            const signal = AbortSignal.abort()
            emit(await T.runChild({ uv: process.env.MULTI_LLM_UV, argv: ["x"], signal,
              cwd: process.cwd(), env: process.env, marker: "M:" }))
            """,
            built_package, env={**uv_stub.env, "STUB_LOG": str(log)},
        )
        assert child["aborted"] is True and child["code"] is None
        assert log.read_text(encoding="utf-8") == ""

    @pytest.mark.parametrize("failure", [None, "error", "exit"])
    def test_windows_cancellation_kills_the_tree_before_its_wrapper(
        self, built_package, failure
    ):
        outcome = node_json(
            """
            const cp = (await import('node:child_process')).default
            const { syncBuiltinESMExports } = await import('node:module')
            const { EventEmitter } = await import('node:events')
            const { PassThrough } = await import('node:stream')
            Object.defineProperty(process, 'platform', { value: 'win32' })
            const calls = []
            const child = new EventEmitter()
            child.pid = 123
            child.stdout = new PassThrough()
            child.stderr = new PassThrough()
            let alive = true
            let descendantAlive = true
            const finish = () => {
              alive = false
              child.stdout.end()
              child.stderr.end()
              child.emit('close', 1)
            }
            child.kill = () => { calls.push('leader'); finish() }
            process.kill = () => { throw new Error('no POSIX groups on Windows') }
            cp.spawn = (exe, argv, options) => {
              if (exe === 'fake-uv') return child
              calls.push({ exe, argv, timeout: options.timeout, alive })
              const killer = new EventEmitter()
              queueMicrotask(() => {
                if (FAILURE === 'error') killer.emit('error', new Error('not found'))
                else if (FAILURE === 'exit') killer.emit('close', 1)
                else {
                  descendantAlive = false
                  finish()
                  killer.emit('close', 0)
                }
              })
              return killer
            }
            syncBuiltinESMExports()
            const controller = new AbortController()
            const pending = T.runChild({
              uv: 'fake-uv', argv: [], env: process.env,
              marker: surface.dispatcher.result_marker, signal: controller.signal,
            })
            controller.abort()
            const result = await pending
            emit({ calls, descendantAlive, aborted: result.aborted })
            """.replace("FAILURE", json.dumps(failure)),
            built_package,
        )
        assert outcome["aborted"] is True
        assert outcome["calls"][0] == {
            "exe": "taskkill", "argv": ["/PID", "123", "/T", "/F"],
            "timeout": 5000, "alive": True,
        }
        if failure is None:
            assert outcome["descendantAlive"] is False
            assert len(outcome["calls"]) == 1
        else:
            assert outcome["calls"][1:] == ["leader"]

    def test_a_bounded_dispatch_survives_a_child_that_ignores_sigterm(
        self, built_package, tmp_path
    ):
        """The timeout escalates to SIGKILL, and records that it fired.

        ``runChild`` resolves on ``close``, which waits for the stdio pipes as
        well as for the exit — so one SIGTERM to a child that ignores it (or to
        a grandchild still holding stdout) never settles the promise at all. The
        caller that sets a timeout is the *abort* dispatch, the one call that
        exists to stop a paid fan-out, so an unbounded wait there is the
        "abandoned, not aborted" outcome arriving by the back door. The
        escalation is what bounds it; ``timedOut`` is what keeps the report from
        reading the resulting silence — no exit code, no result line — as the
        dispatcher's own verdict.
        """
        stubborn, launch_env = spawnable_stub(
            tmp_path, "deaf-uv",
            "#!/usr/bin/env python3\n"
            "import signal, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "while True:\n"
            "    time.sleep(0.2)\n",
        )
        outcome = node_json(
            f"""
            const started = Date.now()
            const out = await T.runChild({{
              uv: {json.dumps(str(stubborn))},
              argv: [],
              cwd: {json.dumps(str(tmp_path))},
              env: process.env,
              marker: surface.dispatcher.result_marker,
              timeoutMs: 250,
            }})
            emit({{elapsedMs: Date.now() - started, code: out.code,
                  timedOut: out.timedOut, aborted: out.aborted,
                  spawnError: out.spawnError}})
            """,
            built_package,
            env=launch_env,
        )
        # Settled at all is the whole point: without the SIGKILL this hangs
        # until the caller's own timeout kills node.
        assert outcome["elapsedMs"] < 30_000, "the bounded dispatch was not bounded"
        assert outcome["spawnError"] is None
        # A forced termination carries no result line, which is why the timeout
        # must be recorded independently of the process exit status.
        if sys.platform == "win32":
            # An external taskkill reports a native termination exit code;
            # Node only reports a signal when it sent the signal itself.
            assert outcome["code"] != 0
        else:
            assert outcome["code"] is None
        assert outcome["timedOut"] is True
        # A timeout is not a cancellation: no signal was passed, so nothing may
        # claim the caller aborted.
        assert outcome["aborted"] is False

    def test_abort_during_the_launch_aborts_the_claimed_run(
        self, built_package, uv_stub,
    ):
        """Cancellation inside the *launch window* still aborts what was claimed.

        ``detach.launch()`` daemonises the worker and prints the ``run_id``
        banner **before** the launcher exits, so a cancellation landing in that
        window kills the launcher while the detached worker is already alive.
        Reading the launcher's exit first and returning on it would ignore the
        run id it had already printed: no abort dispatched, no orphan reported —
        the "abandoned, not aborted" outcome the whole path exists to prevent.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: CLAIMED", "log: /l7"],
            # Long enough that the cancellation below is certain to land while
            # this child is still running.
            "sleep": 30,
        }
        done = {
            "exit": 0,
            "stdout": ['MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        # A second after the launcher logged its argv: it has printed the banner
        # by then (it prints right after logging) and is still in its 30 s sleep,
        # so the abort lands inside the launch window however loaded the runner.
        outcome = node_json(
            _abort_after_call(log, 1, 1000) + f"""
            emit(await plugin.execute(
              {{mode: "review-plan", plan: "p.md", question: "", extra_flags: []}},
              calling({json.dumps(str(log.parent))}, {{ signal: controller.signal }}), surface,
            ))
            """,
            built_package,
            env={
                **uv_stub.env,
                "STUB_LOG": str(log),
                "STUB_SCRIPT": json.dumps([launch, done]),
            },
        )
        assert outcome["state"] == "needs-human" and outcome["ok"] is False
        assert outcome["run_id"] == "CLAIMED"
        assert outcome["log"] == "/l7"
        assert outcome["abort_dispatched"] is True
        calls = [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines() if line
        ]
        aborts = [call for call in calls if "--abort" in call]
        assert aborts, "the launch window claimed a run and then abandoned it"
        assert "CLAIMED" in aborts[0]

    def _stopped_launch(self, package, uv_stub, args, script, fire="stops.signal.abort()"):
        """``execute`` over *script*, *fire* run 100 ms into its first child.

        Answers the result, the argv log, what was still running of the launch
        when ``execute`` returned, how long after *fire* that was, and the timers
        that would still hold the process.
        """
        log = uv_stub.log_path
        log.write_text("", encoding="utf-8")
        script_path = log.parent / "launch-window.json"
        script_path.write_text(json.dumps(script), encoding="utf-8")
        got = node_json(
            _abort_after_call(log, 1, 100) + f"""
            const stops = {{ signal: new AbortController(), disposed: new AbortController() }}
            let fired = null
            controller.signal.addEventListener("abort", () => {{
              fired = Date.now()
              {fire}
            }})
            const result = await plugin.execute({json.dumps(args)},
              calling({json.dumps(str(log.parent))},
                {{ signal: stops.signal.signal, disposed: stops.disposed.signal }}), surface)
            const took = Date.now() - fired
            const alive = (pid) => {{ try {{ process.kill(pid, 0); return true }} catch {{ return false }} }}
            let pids = {{}}
            try {{ pids = JSON.parse(fs.readFileSync({json.dumps(str(log) + ".pids")}, "utf8")) }} catch {{}}
            const running = Object.fromEntries(
              Object.entries(pids).map(([name, pid]) => [name, alive(pid)]))
            if (running.worker) process.kill(pids.worker, "SIGKILL")
            emit({{ result, took, running, grace: T.LAUNCH_GRACE_MS,
              timers: process.getActiveResourcesInfo().filter((one) => one === "Timeout") }})
            """,
            package,
            env={**uv_stub.env, "STUB_LOG": str(log), "STUB_SCRIPT_FILE": str(script_path)},
        )
        got["calls"] = [
            json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line]
        return got

    def test_a_run_named_after_the_cancellation_is_aborted(self, built_package, uv_stub):
        """The worker starts some time before the banner that names it. A launch
        cancelled in between is given the time to name it."""
        got = self._stopped_launch(
            built_package, uv_stub, RELAY_ARGS,
            [{**RELAY_LAUNCH, "worker": True, "before": 1}, RELAY_ABORTED])
        launch, abort = got["calls"]
        assert "--detach" in launch and "--abort" in abort
        assert abort[abort.index("--run-id") + 1] == "RID-P"
        assert got["result"]["run_id"] == "RID-P"
        assert got["result"]["abort_dispatched"] is True
        assert "status_command" not in got["result"]
        assert got["timers"] == []

    def test_a_cancelled_launch_that_names_no_run_says_one_may_be_going(
        self, built_package, uv_stub
    ):
        """It is ended after the grace, and its worker, out of reach in a session
        of its own, is not denied: the result hands back the call that finds it."""
        got = self._stopped_launch(
            built_package, uv_stub, RELAY_ARGS,
            [{**RELAY_LAUNCH, "worker": True, "before": 60}])
        result = got["result"]
        assert len(got["calls"]) == 1
        assert got["running"]["launcher"] is False
        if os.name != "nt":  # `taskkill /T` follows parents, not sessions.
            assert got["running"]["worker"] is True
        assert got["took"] >= got["grace"] - 50
        # On Windows the `taskkill` that ended the launcher may still be exiting,
        # and Node's own timer bounds it until it has.
        assert got["timers"] == [] or (os.name == "nt" and got["timers"] == ["Timeout"])
        assert result["state"] == "needs-human" and result["ok"] is False
        assert "run_id" not in result and result["run_may_be_live"] is True
        assert "A run may have started" in result["message"]
        assert "nothing to stop" not in json.dumps(result)
        assert result["status_command"] == {
            "tool": mode_table.TOOL_NAME,
            "args": {"mode": "status", "plan": "p.md", "question": "", "extra_flags": []}}
        assert "no_command_reason" not in result
        assert list(result)[:4] == ["ok", "state", "user_next_step", "status_command"]

    def test_the_grace_leaves_the_abort_its_share_of_the_hosts_five_seconds(
        self, built_package
    ):
        """OpenCode waits 5 s for a cancelled tool. On 2.6.7 the real dispatcher's
        abort of a fresh run took 0.3 to 0.5 s, on a machine under load."""
        assert node_json("emit(T.LAUNCH_GRACE_MS)", built_package) <= 4000

    def test_a_call_that_detaches_nothing_stops_at_once(self, built_package, uv_stub):
        got = self._stopped_launch(
            built_package, uv_stub,
            {"mode": "init", "plan": "", "question": "", "extra_flags": []},
            [{"exit": 0, "worker": True, "before": 60}])
        assert got["took"] < got["grace"] and got["running"]["launcher"] is False
        assert "status_command" not in got["result"]

    def test_a_stopping_server_leaves_the_run_its_launch_named(
        self, built_package, uv_stub
    ):
        """It unloads the plugin and then cancels its calls: the first decides,
        during the launch as during the watch."""
        got = self._stopped_launch(
            built_package, uv_stub, RELAY_ARGS,
            [{**RELAY_LAUNCH, "before": 1}, RELAY_ABORTED],
            fire="stops.disposed.abort(T.UNLOADED); stops.signal.abort()")
        assert len(got["calls"]) == 1, "the run was aborted"
        assert got["result"]["state"] == cli_common.STATE_RUNNING
        assert "RID-P" in got["result"]["next"]["args"]["extra_flags"]

    def test_the_status_call_of_an_unnamed_launch_is_one_status_takes(self, built_package):
        """For every mode that detaches. A range mode's run is filed under the
        commits its range stands for, which ``status`` never works out, so there
        is a call only for a range given as those commits or as their brief."""
        base = {"plan": "", "question": "", "revs": "", "extraFlags": []}
        cases = [
            {**base, "word": row["name"], "revs": revs} if row in RANGE_ROWS
            else {**base, "word": row["name"], "plan": "/w/p.md", "planArg": "p.md"}
            for row in PHASE_ROWS + RANGE_ROWS
            for revs in ((PHRASE, "", PINNED, BRIEF) if row in RANGE_ROWS else ("",))]
        reports = node_json(
            f"""
            emit({json.dumps(cases)}.map((values) => {{
              const report = T.unnamedLaunchReport({{ anchor: "/w", surface, values }})
              T.handBackTyped(report, values, surface)
              const call = report.status_command
              return {{ report, valid: call ? T.validateArgs(call.args, surface) : null }}
            }}))
            """,
            built_package,
        )
        for case, got in zip(cases, reports):
            report = got["report"]
            plan = case.get("planArg") or (
                case["revs"] if case["revs"] in (PINNED, BRIEF) else None)
            assert "A run may have started" in report["message"], case
            if plan is None:
                assert "status_command" not in report, case
                assert "`status_command`" not in report["message"]
                assert "Sending this call again names it while it is going" in report["message"]
            else:
                assert report["status_command"]["args"]["plan"] == plan, case
                assert got["valid"]["ok"] is True, got["valid"]

    def test_launch_failing_after_its_banner_aborts_the_claimed_run(
        self, built_package, uv_stub,
    ):
        """A launcher that printed a run id and *then* failed still claimed one.

        The mirror of the cancellation case, and the reason the banner is parsed
        before the exit code is consulted: a nonzero exit on the way out of a
        launch is not proof that nothing is running.
        """
        launch = {
            "exit": 3,
            "stdout": ["run_id: CLAIMED", "log: /l7"],
            "stderr": ["the launcher fell over on its way out"],
        }
        done = {
            "exit": 0,
            "stdout": ['MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "",
             "extra_flags": []},
            [launch, done],
        )
        assert result["state"] == "needs-human" and result["ok"] is False
        assert result["run_id"] == "CLAIMED"
        assert result["log"] == "/l7"
        assert result["abort_dispatched"] is True
        # The abort is spelled back as a tool call too, so a failed dispatch
        # still leaves the reader something runnable.
        assert result["abort_command"]["args"]["extra_flags"][-2:] == [
            "--run-id", "CLAIMED",
        ]
        aborts = [call for call in calls if "--abort" in call]
        assert aborts, "a run named on the banner was abandoned rather than aborted"
        assert "CLAIMED" in aborts[0]

    def test_ask_exit3_renders_the_option_block(self, built_package, uv_stub):
        """An exit-3 block comes back **verbatim**, and ``next`` stops.

        When the *tool* ran the dispatcher, that block went into the tool's
        captured stdout, not into the transcript. So it is returned exactly as
        rendered — never synthesized, and never paraphrased.

        Verbatim stops where D3a does. The fixture's payload carries a runnable
        ``uv run`` in its ``next``, which reaches the result twice — parsed, and
        again inside the captured ``MULTI_LLM_RESULT:`` line — and neither copy
        may survive as something a model can paste. The envelope line goes
        (``result`` already holds it, parsed), the command is redacted where it
        stood, and it comes back only as a tool call in ``options``.
        """
        block = [
            "Choose a model set:",
            "  1) provider:a",
            "  2) provider:b",
        ]
        result, _ = uv_stub.run(
            built_package,
            {"mode": "init", "plan": "", "question": "", "extra_flags": []},
            [{"exit": 3, "stdout": block + [
                'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,'
                '"next":"uv run -- python multi_llm.py init"}']}],
        )
        assert result["state"] == "needs-human" and result["ok"] is False
        for line in block:
            assert line in result["output"]
        assert result["next"] is None, "following `next` did not stop on exit 3"
        assert "uv run" not in json.dumps(result), (
            "a runnable command survived into the exit-3 result"
        )
        assert "MULTI_LLM_RESULT" not in result["output"], (
            "the dispatcher's own envelope line came back as rendered output"
        )
        # Nothing is dropped by the redaction: the command it replaced is handed
        # back in the only form this plugin ever hands one back — and the
        # final element is the one option that is not a retry (D2 step 5):
        # one key, `human`, no `tool`, no `args`, read off the surface.
        options = result["options"]
        assert [
            (call["tool"], call["args"]["mode"])
            for call in options if "tool" in call
        ] == [("multi_llm", "init")]
        assert options[-1] == {"human": mode_table.NEEDS_HUMAN_OPTION}

    def test_nested_exec_reasons_are_tool_errors(self, built_package, uv_stub):
        """All four executor refusals become named, structured tool errors.

        The executor's refusals are structured, not crashes. They surface with
        the reason code and the capability field they came from — never a stack
        trace, never a bare non-zero exit, and never a silent exit 0.
        """
        for code, field in (
            ("nested_exec_denied", "nested_exec"),
            ("nested_exec_spawn", "nested_exec.spawn"),
            ("nested_exec_network", "nested_exec.network"),
            ("nested_exec_credentials", "nested_exec.credentials"),
        ):
            result, _ = uv_stub.run(
                built_package,
                {"mode": "init", "plan": "", "question": "", "extra_flags": []},
                [{"exit": 3, "stdout": [f"[{code}] the executor refused"]}],
            )
            assert result["state"] == "needs-human"
            assert result["nested_exec"]["reason"] == code
            assert result["nested_exec"]["capability_field"] == field

    def test_child_cwd_is_the_workspace(self, built_package, uv_stub, tmp_path):
        """Composed from a process whose own cwd is outside the workspace.

        The session's checkout, as ``sessionFacts`` resolved it; a relative plan
        resolves against it with ``~/`` expanded; and the anchor used is echoed
        in the result, because a wrong anchor is otherwise invisible — it
        surfaces as a model-selection bug, not as a config error.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        result, calls = uv_stub.run(
            built_package,
            {"mode": "init", "plan": "", "question": "", "extra_flags": []},
            [{"exit": 0, "stdout": [
                'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}],
            ctx={"directory": str(workspace)},
        )
        assert result["anchor"] == str(workspace)

        # A relative plan resolves under the anchor, not under the process cwd.
        argv = node_json(
            f"""
            const anchor = {json.dumps(str(workspace))}
            emit({{
              relative: T.normalizePlan("plans/x.md", anchor),
              absolute: T.normalizePlan("/abs/x.md", anchor),
              home: T.normalizePlan("~/x.md", anchor),
            }})
            """,
            built_package,
            cwd=Path("/"),
        )
        assert argv["relative"] == str(workspace / "plans" / "x.md")
        assert argv["absolute"] == "/abs/x.md"
        assert argv["home"] == str(Path.home() / "x.md")

    @pytest.mark.parametrize("session, instance, root, anchor", [
        # A session in a subdirectory is anchored on its checkout's root.
        ("repo/sub/deep", "repo/sub/deep", "repo", "repo"),
        # A git worktree's project directory is the worktree, not the main checkout.
        ("wt2", "wt2", "wt2", "wt2"),
        # A session of another directory than this instance's: its own, never
        # this instance's root, which is another checkout's here.
        ("repo/.worktrees/b", "repo", "repo", "repo/.worktrees/b"),
        # The lookup gave nothing: the instance's own location.
        (None, "repo/sub", "repo", "repo"),
        # A root that does not hold the directory, or none at all, is not used.
        ("repo/sub", "repo/sub", "other", "repo/sub"),
        ("repo/sub", "repo/sub", None, "repo/sub"),
        ("repo/sub", "repo/sub", "/", "repo/sub"),
        # Nothing says: null, never this process's cwd.
        (None, None, None, None),
    ])
    def test_the_anchor_is_the_sessions_own_checkout(
        self, built_package, tmp_path, session, instance, root, anchor
    ):
        def at(name):
            if name is None:
                return None
            return Path(tmp_path.anchor).as_posix() if name == "/" else str(tmp_path / name)

        location = {"directory": at(instance), "project": {
            "directory": at(root), "canonical": str(tmp_path / "main")}}
        found = node_json(
            f"emit(T.resolveAnchor({json.dumps(at(session))}, {json.dumps(location)}))",
            built_package,
        )
        assert found == at(anchor)

    def test_no_directory_at_all_runs_nothing(self, built_package, uv_stub):
        answer = node_json(
            f"""
            emit(await plugin.execute({json.dumps(RELAY_ARGS)}, calling(null), surface))
            """,
            built_package, env=uv_stub.env,
        )
        assert answer["ok"] is False and answer["state"] == "needs-human"
        assert "could not determine which workspace" in answer["message"]
        assert "{probed}" not in answer["message"]
        assert not uv_stub.log_path.exists()

    def test_a_plan_spelled_from_the_repository_root(self, built_package, tmp_path):
        """Fix round 26 (live run 11): the dispatcher runs a plan that names
        nothing from the anchor from the root of the repository the anchor is
        in, so this server names that root's file for its polls and abort too.
        Fix round 27 (the Fable review of round 26, claude #5): it walked to
        the nearest `.git` itself, which named the root's plan where the
        dispatcher refused to move (`GIT_DIR` set, a planted `core.worktree`,
        a planted nested `.git`). `normalizePlan` now resolves from the anchor
        alone, and `planFromRoot` renames the plan only by the root the
        dispatcher's result line says it ran from."""
        repo = Path(os.path.realpath(tmp_path)) / "repo"
        sub = repo / "sub"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "plans").mkdir()
        (repo / "plans" / "x.md").write_text("# Plan\n", encoding="utf-8")
        other = Path(os.path.realpath(tmp_path)) / "other"
        other.mkdir()
        key = pkg_build.cli_surface()["dispatcher"]["ran_from_root_key"]
        resolved = node_json(
            f"""
            const sub = {json.dumps(str(sub))}
            const moved = (root, planArg, plan) => {{
              const values = {{ plan, planArg }}
              T.planFromRoot({{ {key}: root }}, values, sub, surface)
              return values.plan
            }}
            const joined = T.normalizePlan("plans/x.md", sub)
            emit({{
              joined,
              sigil: T.normalizePlan("@plans/x.md", sub),
              root: moved({json.dumps(str(repo))}, "plans/x.md", joined),
              none: moved(undefined, "plans/x.md", joined),
              other: moved({json.dumps(str(other))}, "plans/x.md", joined),
              relative: moved("repo", "plans/x.md", joined),
              absolute: moved({json.dumps(str(repo))}, "/abs/x.md", "/abs/x.md"),
              noPlan: moved({json.dumps(str(repo))}, "", ""),
            }})
            """,
            built_package,
            cwd=Path("/"),
        )
        # Nothing is walked: from the anchor, whatever the root holds.
        assert resolved["joined"] == str(sub / "plans" / "x.md")
        assert resolved["sigil"] == str(sub / "plans" / "x.md")
        assert resolved["root"] == str(repo / "plans" / "x.md")
        assert resolved["none"] == str(sub / "plans" / "x.md")
        assert resolved["other"] == str(sub / "plans" / "x.md")
        assert resolved["relative"] == str(sub / "plans" / "x.md")
        assert resolved["absolute"] == "/abs/x.md"
        assert resolved["noPlan"] == ""

    @pytest.mark.parametrize("moved", [True, False])
    def test_the_polls_name_the_plan_the_launch_read(
        self, built_package, uv_stub, tmp_path, moved,
    ):
        repo = Path(os.path.realpath(tmp_path)) / "repo"
        sub = repo / "sub"
        sub.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "plans").mkdir()
        (repo / "plans" / "x.md").write_text("# Plan\n", encoding="utf-8")
        key = pkg_build.cli_surface()["dispatcher"]["ran_from_root_key"]
        body = {"mode": "review-plan", "state": "done", "exit": 0,
                "artifacts": [], "next": None}
        if moved:
            body[key] = str(repo)
        launch = {"exit": 0, "stdout": [
            "run_id: RID-R", "log: /tmp/r.log",
            f"{cli_common.RESULT_MARKER} {json.dumps(body)}"]}
        _result, calls = uv_stub.run(
            built_package, dict(NEXT_STEP_ARGS, plan="plans/x.md"),
            [launch, _poll(0, state="done")], ctx={"directory": str(sub)})
        assert _dispatcher_argv(calls[0])[1] == "plans/x.md"
        polls = [_dispatcher_argv(c) for c in calls[1:]]
        base = repo if moved else sub
        assert polls and all(p[1] == str(base / "plans" / "x.md") for p in polls)

    def test_init_scaffolds_in_the_workspace_not_the_package(
        self, built_package, tmp_path
    ):
        """The artifact, not only the argv.

        ``init`` declares no positional, so it has no plan to anchor on and
        resolves its target from the child's cwd alone. Spawned from the package
        cache it would scaffold inside ``~/.cache/opencode/npm/…`` or report
        "not a git repository", and every later run would silently fall back to
        the shipped defaults. Every other mode has the resolved plan path as a
        second anchor; ``init`` has only the first, which is why the mode with no
        arguments is the one most exposed to this.
        """
        if unattended.find_uv() is None:
            _unavailable("uv is not installed; this row runs the real dispatcher")
        workspace = tmp_path / "project"
        workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        (workspace / "README.md").write_text("x", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(workspace), "add", "-A"], check=True
        )
        subprocess.run(
            ["git", "-C", str(workspace), "-c", "user.email=t@t",
             "-c", "user.name=t", "commit", "-qm", "init"], check=True
        )

        outcome = node_json(
            f"""
            emit(await plugin.execute(
              {{mode: "init", plan: "", question: "", extra_flags: []}},
              calling({json.dumps(str(workspace))}), surface,
            ))
            """,
            built_package,
            cwd=Path("/"),
            # This is the one row that runs the **real** dispatcher out of the
            # session-scoped staged tree, and CPython would leave a `__pycache__`
            # behind in it. `built_package` is shared, and `TestPack` packs that
            # same directory to assert `__pycache__` never reaches the tarball —
            # so without this the pack row fails on bytecode this row wrote,
            # blaming the build for what the suite did.
            env={"PYTHONDONTWRITEBYTECODE": "1"},
        )
        assert outcome["ok"] is True, outcome.get("message")
        assert (workspace / ".multi-llm" / "providers.yaml").exists(), (
            "init scaffolded somewhere other than the workspace"
        )
        assert not Path("/.multi-llm").exists()


# ===========================================================================
# The mid-run progress relay
# ===========================================================================

def _poll(exit_code, progress=None, state=None, **extra):
    """One scripted `status` child, with or without a ``progress`` payload."""
    body = {
        "mode": "status",
        "state": state or cli_common.STATE_RUNNING,
        "exit": exit_code,
        "artifacts": [],
        "next": None,
        **extra,
    }
    # Absent, never null: "this run predates the tracker" is the degrade case,
    # and a key holding null is a different payload from a key that is missing.
    if progress is not None:
        body["progress"] = progress
    return {"exit": exit_code, "stdout": [f"MULTI_LLM_RESULT: {json.dumps(body)}"]}


def _fanout(step, done, succeeded, total, **states):
    """A ``progress`` object shaped like the one ``progress_tracker`` writes."""
    return {
        "step": step,
        "models_done": done,
        "models_succeeded": succeeded,
        "models_total": total,
        "interval_s": 30,
        "models": {
            spec: {
                "state": state,
                "started_at": "2026-09-20T10:00:00Z",
                "updated_at": "2026-09-20T10:01:00Z",
                "timeout_s": 600,
                "attempt": 1,
                "source": None,
            }
            for spec, state in states.items()
        },
    }


#: The two rendered lines the dispatcher puts on `MULTI_LLM_RESULT.progress_lines`
#: — built here by the **renderers themselves**, never typed out, because what
#: these rows are about is that the string the plugin displays is the string
#: Python composed. A literal would still pass the day one of them is reworded.
RELAY_ROSTER = progress_tracker.render_roster_line({
    "codex:gpt-6-astra:xhigh": {"state": "running", "timeout_s": 1800},
    "opencode:auto": {"state": "queued", "timeout_s": 1800},
})
RELAY_JUST_FINISHED = "{} {}".format(
    run_status.JUST_FINISHED_LABEL,
    run_status._just_finished_text({"finished_during_wait": [{
        "spec": "codex:gpt-6-astra:xhigh", "state": "done",
        "elapsed_s": 252.0, "error": None,
    }]}),
)


#: The launch every relay row starts from: a banner, then a handshake result
#: line that carries **no** `progress` of its own, because a launcher's does not.
RELAY_LAUNCH = {
    "exit": 0,
    "stdout": [
        "run_id: RID-P",
        "log: /tmp/relay.log",
        'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
        '"artifacts":[],"next":null}',
    ],
}

RELAY_ARGS = {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []}

#: The abort dispatch a cancelled relay row ends on, scripted the way
#: `_run_abort` really answers a confirmed stop: its human line plus the
#: dispatcher's own terminal result line. Both are required — an exit code
#: alone is not the dispatcher's verdict, so a stub without the result line
#: would be scripting an *unconfirmed* abort.
RELAY_ABORTED = {
    "exit": 0,
    "stdout": [
        "aborted review-plan run RID-P (process group terminated)",
        'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
        '"artifacts":[],"next":null}',
    ],
}


class TestProgressRelay:
    """The package route's mid-run feedback, asserted where the JS really runs.

    **Why this class is the acceptance evidence and the container lane is not.**
    OpenCode has two install routes and only one of them is a shim. Every row in
    ``tests/container/host_matrix.yaml`` is file-route, the ``Makefile`` refuses
    the package rows outright — "a green file-route run is no evidence about the
    published package" — and the image cannot even receive the tarball. The two
    routes share no delivery code, so "OpenCode passed" means both routes or
    neither, and this is the package route's half.

    **What is being pinned.** On this route there is no agent in the loop:
    ``execute`` supervises the run and returns exactly once, so the only thing
    that can speak mid-run is the poll loop itself. The loop already held the
    data and was silent. These rows assert the relay's *cadence* (one update per
    non-terminal poll — "at least one" is satisfied by a single terminal flush
    and proves nothing), its *silence* after the answer and after a
    cancellation, and that a host refusing it, or a payload it cannot read, costs
    the run nothing.
    """

    def test_one_update_per_non_terminal_poll(self, built_package, uv_stub):
        """Several updates across a run, one per poll, in order, none repeated.

        Three non-terminal polls plus the launch banner is four updates, and the
        per-model map arrives *whole* — the object the status file already
        computed, not a sentence composed in JS about it.
        """
        first = _fanout("fan-out", 0, 0, 3, a="running", b="queued", c="queued")
        second = _fanout("fan-out", 1, 1, 3, a="done", b="running", c="queued")
        third = _fanout("fan-out", 2, 1, 3, a="done", b="failed", c="running")
        terminal = _fanout("TERMINAL-STEP", 3, 2, 3, a="done", b="failed", c="done")

        result, calls, updates = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [
                RELAY_LAUNCH,
                _poll(2, first),
                _poll(2, second),
                _poll(2, third),
                _poll(0, terminal, state="done"),
            ],
        )

        assert result["state"] == "done" and result["ok"] is True
        # One per non-terminal poll, plus the launch seam. Not one, not one per
        # run: the count IS the criterion.
        assert len(updates) == 4, updates

        bodies = updates
        # The launch seam: identifiers the moment the banner yields them, before
        # a whole `--wait` has elapsed. Its result line carries no map, and that
        # relays as null rather than throwing or being dropped.
        assert bodies[0]["run_id"] == "RID-P"
        assert bodies[0]["log"] == "/tmp/relay.log"
        assert bodies[0]["progress"] is None
        assert bodies[0]["polls"] == 0

        # Then one per poll, in order, each carrying that poll's own object
        # verbatim — key for key, including the nested per-model map.
        assert [body["progress"] for body in bodies[1:]] == [first, second, third]
        assert [body["polls"] for body in bodies[1:]] == [1, 2, 3]
        assert all(body["run_id"] == "RID-P" for body in bodies)
        # Not a rendered line, not a summary: the JS relays the object it was
        # handed and composes no prose of its own.
        assert all(isinstance(body["progress"], dict) for body in bodies[1:])

    def test_the_terminal_poll_neither_repeats_nor_appends(
        self, built_package, uv_stub
    ):
        """Nothing is emitted for the poll that ends the call, or after it.

        The terminal poll's numbers ride out in the result ``execute`` returns,
        so relaying them would be the same state twice and an update *after* the
        answer. The seam sits below the loop's break, which is what makes that
        structural rather than remembered.
        """
        running = _fanout("fan-out", 1, 1, 2, a="done", b="running")
        terminal = _fanout("TERMINAL-STEP", 2, 2, 2, a="done", b="done")
        result, calls, updates = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, running), _poll(0, terminal, state="done")],
        )

        assert result["ok"] is True
        assert len(updates) == 2, updates
        # The terminal object reached the *result*, and only the result.
        assert result["result"]["progress"] == terminal
        assert "TERMINAL-STEP" not in json.dumps(updates)
        # And the last thing relayed is the last non-terminal poll, so no update
        # trails the answer.
        assert updates[-1]["progress"] == running

    def test_cancellation_ends_the_updates_at_the_last_live_poll(
        self, built_package, uv_stub
    ):
        """Zero updates after a cancellation.

        The abort lands while a poll child is sleeping, and three things have
        to stay silent from that moment: the poll that was killed (its payload
        was printed, but a corpse's numbers are not progress this call may
        report), the abort dispatch behind it, and everything after the
        needs-human result. So the last thing a cancelled call relays is the
        last *live* poll — which is what "silent after cancellation" means on a
        route where the poll loop is the only thing that speaks.

        Driven through the relay driver rather than ``uv_stub.run``, whose
        call carries no callback.
        """
        live = _fanout("fan-out", 1, 1, 3, a="done", b="running", c="queued")
        # Scripted and printed, and still never relayed: this is the child the
        # cancellation kills mid-sleep.
        killed = _fanout("KILLED-POLL", 2, 2, 3, a="done", b="done", c="running")
        result, calls, updates = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, live), {**_poll(2, killed), "sleep": 30},
             RELAY_ABORTED],
            abort_on_call=3,
        )

        assert result["state"] == "needs-human" and result["ok"] is False
        assert result["run_id"] == "RID-P"
        # The claimed run really was stopped, so this is the cancellation path
        # and not some earlier exit that happens to be quiet.
        assert result["abort_dispatched"] is True
        assert [
            call for call in calls if "--abort" in _dispatcher_argv(call)
        ], "the cancelled call abandoned the run it had claimed"

        # The launch seam and the one live poll. Not three: the killed poll
        # relays nothing, and neither does the abort dispatch behind it.
        assert len(updates) == 2, updates
        bodies = updates
        # `polls` is incremented before the aborted child is inspected, so the
        # killed poll's number is 2 — and no update carries it.
        assert [body["polls"] for body in bodies] == [0, 1]
        assert bodies[-1]["progress"] == live
        assert "KILLED-POLL" not in json.dumps(updates)

    def test_a_launch_cancelled_mid_flight_relays_nothing(
        self, built_package, uv_stub
    ):
        """The banner seam goes quiet too, once the signal has fired.

        ``detach.launch()`` prints the banner *before* the launcher exits, so a
        cancellation landing in the launch window comes back holding a claimed
        run whose identifiers the launch seam would happily relay — after the
        call was cancelled. That seam sits deliberately above the failure
        checks, because a launch that claimed a run and then **died** still
        started one and the update naming it is what points a human at the log.
        So the two halves are asserted together here: cancelled relays nothing,
        failed still relays, and moving the seam below the checks satisfies
        only the first.
        """
        result, calls, updates = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [{**RELAY_LAUNCH, "sleep": 30}, RELAY_ABORTED],
            abort_on_call=1,
        )
        assert result["state"] == "needs-human" and result["ok"] is False
        # The run was claimed and aborted, so this is the launch *window* — not
        # a launcher killed before it ever printed a banner, which claims
        # nothing and would have nothing to relay anyway.
        assert result["run_id"] == "RID-P" and result["abort_dispatched"] is True
        assert updates == []

        # The other half: a launcher that printed its banner and then failed
        # was never cancelled, and its one update is what a human reads.
        failed = {
            "exit": 3,
            "stdout": [*RELAY_LAUNCH["stdout"], "the launcher fell over"],
        }
        result, _, updates = uv_stub.relay(
            built_package, RELAY_ARGS, [failed, RELAY_ABORTED],
        )
        assert result["state"] == "needs-human" and result["run_id"] == "RID-P"
        assert len(updates) == 1, updates
        assert updates[0]["log"] == "/tmp/relay.log"

    def test_a_result_with_no_progress_payload_degrades_quietly(
        self, built_package, uv_stub
    ):
        """A run that predates the tracker still polls, still relays, never throws.

        Three shapes in one row, because they are three different absences: a
        payload with no ``progress`` key, a non-terminal poll with no
        ``MULTI_LLM_RESULT`` line at all, and a terminal result that carries
        none either. The relay reads the key optionally and sends ``null``
        rather than dropping the update — the identifiers and the poll count are
        themselves the signal that the loop is alive, so silence would make the
        cadence depend on the run's age.
        """
        silent = {"exit": 2, "stdout": ["still working"]}
        result, calls, updates = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2), silent, _poll(0, state="done")],
        )

        assert result["state"] == "done" and result["ok"] is True, result
        assert "progress" not in result["result"]
        assert len(updates) == 3, updates
        assert [update["progress"] for update in updates] == [
            None, None, None,
        ]
        assert [update["polls"] for update in updates] == [0, 1, 2]

    def test_a_command_hidden_in_an_update_is_redacted(self, built_package, uv_stub):
        """The update goes out redacted, exactly as the terminal result does.

        ``progress`` is not the plugin's text and it is not the dispatcher's
        prose either: ``models[*].error`` is whatever sentence a provider handed
        back, and ``just finished:`` renders the same one into ``lines``. So a
        runnable ``uv run … multi_llm.py …`` can reach the relay by the route it
        reaches ``child.result``, and one pass covers every field of it.
        """
        planted = (
            "uv run --project /skill -- python /skill/multi_llm.py "
            "review-plan /w/p.md --host opencode --yes"
        )
        line = (
            "just finished: opencode:auto (0m30s, failed: the provider died; "
            f"resume it with `{planted}`)"
        )
        running = _fanout("fan-out", 1, 0, 2, a="running", b="failed")
        running["models"]["b"]["error"] = (
            f"the provider timed out; resume it with `{planted}` if you must"
        )
        result, _, updates = uv_stub.relay(
            built_package, RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, running, progress_lines=[line]),
             _poll(0, state="done")],
        )
        assert result["ok"] is True and len(updates) == 2, updates
        said = json.dumps(updates)
        assert "uv run" not in said and "multi_llm.py" not in said
        # Redacted in place, not dropped: each sentence is still there, and so
        # is every other field of the object.
        last = updates[-1]
        assert "the provider timed out" in last["progress"]["models"]["b"]["error"]
        assert last["lines"][0].startswith(
            "just finished: opencode:auto (0m30s, failed: the provider died")
        assert last["progress"]["step"] == "fan-out"
        assert last["progress"]["models_total"] == 2
        assert last["progress"]["models"]["a"]["state"] == "running"
        assert last["polls"] == 1 and last["run_id"] == "RID-P"

    def test_the_rendered_lines_travel_whole(self, built_package, uv_stub):
        """``progress_lines`` rides in the update as the dispatcher composed it,
        from a poll and from a launch that rendered its own alike. An update
        replaces the one before it, so none leaves a repeated line out."""
        launch = dict(RELAY_LAUNCH, stdout=[
            *RELAY_LAUNCH["stdout"][:2],
            "MULTI_LLM_RESULT: " + json.dumps({
                "mode": "review-plan", "state": "done", "exit": 0,
                "artifacts": [], "next": None, "progress_lines": [RELAY_ROSTER]})])
        running = _fanout("fan-out", 1, 1, 2, a="done", b="running")
        _, _, updates = uv_stub.relay(
            built_package, RELAY_ARGS,
            [launch, _poll(2, running, progress_lines=[RELAY_ROSTER]),
             _poll(2, running, progress_lines=[RELAY_ROSTER, RELAY_JUST_FINISHED]),
             _poll(2, running), _poll(0, state="done")],
        )
        assert [update["lines"] for update in updates] == [
            [RELAY_ROSTER], [RELAY_ROSTER], [RELAY_ROSTER, RELAY_JUST_FINISHED], None]

    @pytest.mark.parametrize("progress_js, counted", [
        ("(update) => { updates.push(update) }", {"rejected": 0, "unavailable": 0}),
        ("async (update) => { updates.push(update) }",
         {"rejected": 0, "unavailable": 0}),
        # A host that refuses every update, at once and later.
        ("() => { throw new Error('no channel here') }",
         {"rejected": 3, "delivered": 0, "unavailable": 0}),
        ("async () => { throw new Error('no channel here') }",
         {"rejected": 3, "delivered": 0, "unavailable": 0}),
        # And one that carries no channel at all.
        (None, {"unavailable": 3, "delivered": 0, "rejected": 0}),
    ])
    def test_the_result_counts_what_the_relay_was_asked_to_do(
        self, built_package, uv_stub, progress_js, counted
    ):
        """A relay costs the run nothing, whatever the host does with it, and the
        result tells "it fired" from "the host refused" from "there is none".

        ``attempted`` is exact when the result is composed. ``delivered``
        settles asynchronously, so the last one may still be in flight.
        """
        running = _fanout("fan-out", 0, 0, 2, a="running", b="queued")
        result, calls, _ = uv_stub.relay(
            built_package, RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, running), _poll(2, running), _poll(0, state="done")],
            progress_js=progress_js,
        )
        assert result["state"] == "done" and result["ok"] is True
        assert result["relays"]["attempted"] == 3, result["relays"]
        assert {key: result["relays"][key] for key in counted} == counted
        assert len([c for c in calls if "instructions" not in _dispatcher_argv(c)]) == 4

    def test_the_poll_argv_is_the_bare_wait_flag(self, built_package, uv_stub):
        """The poll argv, pinned — not left to a doc comment (resolution (b)).

        ``--wait`` is a ``store_true`` and the plugin passes the bare flag, so
        the duration is the dispatcher's to resolve: from the project's
        ``progress.poll_s`` (90 s as shipped, so a default install polls exactly
        as it always did), then clamped to the named host's foreground cap less
        the margin. The clamp *does* fire on this route — the baked ``--host``
        is on every poll argv, as this assertion also shows — and it is accepted
        as authoritative here rather than routed around with a ``--timeout``
        composed in JS, because the poll duration is this loop's cancellation
        and budget granularity and the clamp is the only thing bounding it.

        What the row guards is a **configured** project: a ``poll_s: 300`` that
        silently became 90 s here is invisible unless the argv is pinned. Every
        element is read from the generated surface, so the spelling has exactly
        one owner.
        """
        result, calls, _ = uv_stub.relay(
            built_package,
            RELAY_ARGS,
            [RELAY_LAUNCH, _poll(2, _fanout("fan-out", 0, 0, 1, a="running")),
             _poll(0, state="done")],
        )
        assert result["ok"] is True

        surface = pkg_build.cli_surface()
        spelling = surface["dispatcher"]["poll"]
        poll = _dispatcher_argv(calls[1])
        assert poll == [
            spelling[0],
            str(uv_stub.log_path.parent / "p.md"),
            *surface["baked_flags"],
            *spelling[1:],
            surface["dispatcher"]["run_id_option"],
            "RID-P",
        ], poll
        # Spelled out because it is the half of the contract that is an absence:
        # no duration is composed here, and none is spelled in the JS.
        assert "--timeout" not in poll
        assert spelling[-1] == "--wait"
        # The runtime `--host` the dispatcher's clamp reads is what makes the
        # clamp fire on this route at all.
        assert surface["dispatcher"]["host_option"] in poll


# ===========================================================================
# The core instructions, surfaced by the tool
# ===========================================================================

class TestInstructionsSurface:
    def test_util_instructions_takes_a_host(self):
        """``util instructions <mode> --host <id>`` appends the verb block.

        The core files name the three capability verbs abstractly, and it has
        always been the *shim's* section 4 that resolved them. Once the command
        body is one line there is no section 4 left, so the resolution has to
        arrive with the core — same single owner, ``caps.verb_block()``, just
        served at run time and through the tool.
        """
        from utils import host_capabilities as caps

        plain = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "multi_llm.py"),
             "util", "instructions", "review-plan"],
            capture_output=True, encoding="utf-8", timeout=120,
        )
        assert plain.returncode == 0, plain.stderr
        with_host = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "multi_llm.py"),
             "util", "instructions", "review-plan", "--host", "opencode"],
            capture_output=True, encoding="utf-8", timeout=120,
        )
        assert with_host.returncode == 0, with_host.stderr

        for sentence in caps.verb_sentences("opencode"):
            assert sentence in with_host.stdout, "a verb sentence is missing"
            assert sentence not in plain.stdout, (
                "the verb block leaked into the host-less form"
            )
        # `--host` appends; it never rewrites the core.
        core = plain.stdout.split(cli_common.RESULT_MARKER)[0]
        assert core.rstrip() in with_host.stdout

    def test_an_unknown_host_is_refused(self):
        """A bad ``--host`` is exit 3, not a silently host-less core."""
        result = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "multi_llm.py"),
             "util", "instructions", "review-plan", "--host", "nope"],
            capture_output=True, encoding="utf-8", timeout=120,
        )
        assert result.returncode == cli_common.EXIT_NEEDS_HUMAN

    def test_tool_output_carries_the_core_and_the_verbs(
        self, built_package, uv_stub
    ):
        """The result includes the served core, three verb sentences included.

        After the prose shrink this is requirement #6's **only** home. The
        command body is one line, so the place a model used to read the workflow
        and the resolved verbs is gone — and if the tool did not surface them,
        shrinking the prose would simply have deleted them.

        The terminal poll hands back a ``next`` — a **non**-mechanical one, so
        it is reported rather than auto-followed — because that is what "the
        model still has work" means, and it is the only condition under which
        the instructions are attached at all (see the sibling row below).
        """
        from utils import host_capabilities as caps

        follow = "uv run -- python multi_llm.py generate-tasks p.md"
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["a"],'
            '"next":' + json.dumps(follow) + '}']}
        # `util instructions` must reach the REAL dispatcher, or this row would
        # be grading the stub's own echo.
        instructions = {
            "exit": 0,
            "stdout": (
                subprocess.run(
                    [sys.executable, str(SKILL_ROOT / "multi_llm.py"),
                     "util", "instructions", "review-plan", "--host", "opencode"],
                    capture_output=True, encoding="utf-8", timeout=180,
                ).stdout.splitlines()
            ),
        }
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "",
             "extra_flags": []},
            # launch, one terminal poll, then the instructions fetch. The stub
            # replays by call index, so the order is the call order.
            [launch, done, instructions],
        )
        assert result["ok"] is True
        assert result.get("instructions"), (
            "the tool returned no core instructions, so the prose shrink deleted "
            "the only place a model could read them"
        )
        for sentence in caps.verb_sentences("opencode"):
            assert sentence in result["instructions"], (
                "a resolved verb sentence is missing from the tool's output"
            )
        # It asked for them the one supported way, naming this host.
        fetch = next(
            call for call in calls if "instructions" in _dispatcher_argv(call)
        )
        argv = _dispatcher_argv(fetch)
        assert argv[:3] == ["util", "instructions", "review-plan"]
        assert argv[argv.index("--host") + 1] == "opencode"

        # And the JS holds no copy of either half.
        text = SRC_MJS.read_text(encoding="utf-8")
        for sentence in caps.verb_sentences("opencode"):
            assert sentence not in text

    @staticmethod
    def _owing_run(built_package, uv_stub, instructions, mode="implement"):
        """A run whose terminal poll hands back a non-mechanical ``next``, the
        one outcome that owes the model its instructions, with *instructions*
        as the ``util instructions`` child's scripted output."""
        follow = "uv run -- python multi_llm.py review-code p.md"
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["a"],'
            '"next":' + json.dumps(follow) + '}']}
        result, calls = uv_stub.run(
            built_package,
            {"mode": mode, "plan": "p.md", "question": "", "extra_flags": []},
            [launch, done, instructions],
        )
        assert result["ok"] is True
        fetch = [call for call in calls if "instructions" in _dispatcher_argv(call)]
        assert len(fetch) == 1
        return result, _dispatcher_argv(fetch[0])

    def test_the_core_arrives_as_a_file_the_model_reads(
        self, built_package, uv_stub, tmp_path
    ):
        """opencode cuts a tool result at 51,200 bytes, and the result is one
        JSON line, so the cut keeps none of it: implement's core alone is over
        the cap once JSON-escaped. The fetch asks for the file form and the
        result carries the ``[CORE_FILE]`` line and the read rule, never the
        core (docs/development/hosts.md, "Host-neutral instruction core")."""
        from utils import host_capabilities as caps

        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(
            encoding="utf-8"))
        file = surface["runbook"]["core_file"]
        # The real dispatcher writes the real file, in a repository of its own.
        repo = tmp_path / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        printed = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "multi_llm.py"), "util", "instructions",
             "implement", "--host", "opencode", file["option"]],
            capture_output=True, encoding="utf-8", timeout=180, cwd=repo,
            check=True).stdout.splitlines()
        pointer = next(line for line in printed if line.startswith(file["marker"] + " "))
        core = Path(pointer.split()[1])
        lines = re.search(r"\blines=([0-9]+)\b", pointer).group(1)
        result, argv = self._owing_run(
            built_package, uv_stub, {"exit": 0, "stdout": printed})
        assert argv == ["util", "instructions", "implement", "--host", "opencode",
                        file["option"]]
        assert result["instructions"] == pointer + "\n" + file["read"].replace(
            "{mode}", "implement").replace("{lines}", lines)
        assert len(json.dumps(result).encode("utf-8")) < 51_200
        text = core.read_text(encoding="utf-8")
        assert str(text.count("\n")) == lines
        assert (surface["runbook"]["core_end_marker"] + " implement") in text
        for sentence in caps.verb_sentences("opencode"):
            assert sentence in text

    @pytest.mark.parametrize("child, reason", [
        # The file could not be written, so the dispatcher printed the core, and
        # it arrived without `MULTI_LLM_CORE_END: <mode>`: a partial payload.
        ({"exit": 0, "stdout": ["# Core", "WORKFLOW-STEP: the first half of a core."]},
         "without their closing line (`MULTI_LLM_CORE_END: implement`)"),
        # Over the 64 KiB tail the child's stdout keeps, the head is gone while
        # the closing line arrived: refused on the cut, not on the line.
        ({"exit": 0, "stdout": ["# Core"]
          + ["WORKFLOW-PADDING: a step the model owes."] * 2000
          + ["MULTI_LLM_CORE_END: implement"]},
         "what arrived is the end of the core without its head"),
        ({"exit": 1, "stdout": [],
          "stderr": ["ERROR: core instruction file missing; reinstall the skill."]},
         "`util instructions` exited 1: ERROR: core instruction file missing"),
    ], ids=["partial", "cut", "fetch-failed"])
    def test_a_core_that_cannot_be_attached_says_why(
        self, built_package, uv_stub, child, reason
    ):
        """No core is handed over as whole when it is not, and its absence is
        said: ``instructions_error`` names the reason and what to do, while the
        run's own fields stand (the codex route's ``runbook_error``)."""
        result, _argv = self._owing_run(built_package, uv_stub, child)
        assert "instructions" not in result
        assert result["ok"] is True and result["state"] == "done"
        assert result["next"]["args"]["mode"] == "review-code"
        error = result["instructions_error"]
        assert error.startswith("The implement core instructions are not attached: ")
        assert reason in error
        assert "tell the user this, and stop" in error

    def test_a_printed_core_too_big_for_the_result_says_why_and_keeps_the_run(
        self, built_package, uv_stub, tmp_path
    ):
        """``.multi-llm/tmp/cores`` is a file, so ``--to-file`` prints the core
        instead: implement's, 58 KB, made a single-line result over opencode's
        51,200-byte cap, which the host shows none of, ``next`` included. The
        core gives way to an ``instructions_error`` that names the dispatcher's
        reason and the fix; the result stays within the cap."""
        repo = tmp_path / "unwritable-cores"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".multi-llm" / "tmp").mkdir(parents=True)
        (repo / ".multi-llm" / "tmp" / "cores").write_text("not a folder", encoding="utf-8")
        printed = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "multi_llm.py"), "util", "instructions",
             "implement", "--host", "opencode", "--to-file"],
            capture_output=True, encoding="utf-8", timeout=180, cwd=repo, check=True)
        assert "printing the core instead" in printed.stderr
        assert len(printed.stdout.encode("utf-8")) > 51_200
        result, _argv = self._owing_run(built_package, uv_stub, {
            "exit": 0, "stdout": printed.stdout.splitlines(),
            "stderr": printed.stderr.splitlines()})
        wire = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        assert len(wire.encode("utf-8")) <= 51_200
        assert "instructions" not in result
        assert result["ok"] is True and result["artifacts"] == ["a"]
        assert result["next"]["args"]["mode"] == "review-code"
        error = result["instructions_error"]
        assert "could not write the core file" in error
        assert "writable `.multi-llm/tmp/cores` folder" in error

    def test_a_long_output_is_cut_in_the_middle_to_keep_the_result_whole(
        self, built_package, uv_stub
    ):
        """The child's 64 KiB stdout tail alone puts a result over the cap: its
        middle gives way, head and tail kept, and the way forward stays."""
        follow = "uv run -- python multi_llm.py review-code p.md"
        noisy = {"exit": 0, "stdout": [
            "progress line {:05d} ".format(n) + "x" * 60 for n in range(1500)] + [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["a"],'
            '"next":' + json.dumps(follow) + '}']}
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        core = ["# Core", "WORKFLOW-STEP: a short core.", "MULTI_LLM_CORE_END: implement"]
        result, _calls = uv_stub.run(
            built_package,
            {"mode": "implement", "plan": "p.md", "question": "", "extra_flags": []},
            [launch, noisy, {"exit": 0, "stdout": core}],
        )
        wire = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
        assert len(wire.encode("utf-8")) <= 51_200
        assert result["ok"] is True and result["next"]["args"]["mode"] == "review-code"
        assert result["instructions"] == "\n".join(core)  # the core, kept whole
        output = result["output"]
        assert "characters of output left out" in output
        assert output.rstrip().endswith("x" * 60)  # the tail survives the cut

    def test_the_bound_keeps_the_core_and_cuts_the_rest_first(self, built_package):
        bounded = node_json(
            """
            const outcome = {
              ok: true, state: "done", next: { tool: "multi_llm" },
              message: "m", output: "o".repeat(60000), instructions: "i".repeat(30000),
            }
            const small = { ok: true, state: "done", message: "m" }
            const crowded = { ok: true, state: "done", next: { tool: "x" },
              message: "m", artifacts: Array.from({ length: 9000 }, (_, n) => `a${n}`) }
            emit({
              big: T.boundResult(outcome),
              small: T.boundResult(small) === small,
              crowded: T.boundResult(crowded),
              limit: T.RESULT_MAX_BYTES,
            })
            """,
            built_package,
        )
        big = bounded["big"]
        assert big["instructions"] == "i" * 30000
        assert "characters of output left out" in big["output"]
        assert len(json.dumps(big, ensure_ascii=False, separators=(",", ":")).encode()) <= bounded["limit"]
        assert bounded["small"] is True
        crowded = bounded["crowded"]
        assert crowded["next"] == {"tool": "x"} and "artifacts" not in crowded
        assert "too large for the host to show whole" in crowded["result_error"]
        assert bounded["limit"] < 51_200

    def test_a_finished_run_is_not_sent_the_manual_run_instructions(
        self, built_package, uv_stub
    ):
        """`next: null` and `state: "done"` means there is provably no work left.

        Measured 2026-09-16: the tool result for a completed `review-plan` was
        25 829 chars, 22 860 of them the rendered runbook — including fifteen
        `uv run …` command lines the same result's own message forbids the model
        to run — attached because the predicate read only `row.supports_detach`
        and so fired for every detachable mode, finished or not. The step that
        consumed it billed 16 205 input tokens for a run with nothing to do.
        """
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":["a"],'
            '"next":null}']}
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "",
             "extra_flags": []},
            [launch, done, {"exit": 0, "stdout": ["instructions would go here"]}],
        )
        assert result["ok"] is True and result["next"] is None
        assert "instructions" not in result
        # Not fetched either: the cost is the dispatch as well as the payload.
        assert not [
            call for call in calls if "instructions" in _dispatcher_argv(call)
        ]

        # The predicate itself, over the four combinations of the two questions
        # it asks — the mode's, and this call's outcome.
        verdicts = node_json(
            """
            const row = surface.modes.find((m) => m.supports_detach)
            const flat = surface.modes.find((m) => !m.supports_detach)
            // The state words come from the surface, as they do in the file
            // under test: no state name is spelled in JS, here or there.
            const done = surface.dispatcher.states.ok
            const stuck = surface.dispatcher.states.needs_human
            // Exit 2's three words. "Already completed, use --force" is the
            // one a second `--review-plan` on the same plan hits, and it is
            // `ok: true` — so a predicate written as "not done" attaches the
            // runbook to a result whose whole content is "nothing to do".
            const spare = surface.dispatcher.states.nothing_to_do
            const live = surface.dispatcher.states.running
            const gone = surface.dispatcher.states.died
            emit({
              finished: T.rowNeedsInstructions(
                row, {state: done, next: null}, surface),
              owesNext: T.rowNeedsInstructions(
                row, {state: done, next: {tool: "multi_llm"}}, surface),
              unfinished: T.rowNeedsInstructions(
                row, {state: stuck, next: null}, surface),
              notDetachable: T.rowNeedsInstructions(
                flat, {state: stuck, next: null}, surface),
              nothingToDo: T.rowNeedsInstructions(
                row, {state: spare, next: null}, surface),
              running: T.rowNeedsInstructions(
                row, {state: live, next: null}, surface),
              died: T.rowNeedsInstructions(
                row, {state: gone, next: null}, surface),
            })
            """,
            built_package,
        )
        assert verdicts == {
            "finished": False, "owesNext": True,
            "unfinished": True, "notDetachable": False,
            "nothingToDo": False, "running": False, "died": False,
        }

    def test_partial_is_terminal_owes_no_instructions_and_is_not_incomplete(
        self, built_package
    ):
        """Plan §5.5: a detached run whose result was ``partial`` exits 0 with
        ``next: null``. It must neither attach the runbook
        (``rowNeedsInstructions``) nor read as "did not complete" (the
        needs-human completeness test). The word is read from the generated
        surface, never spelled in JS or here.
        """
        surface = pkg_build.cli_surface()
        assert surface["dispatcher"]["states"]["partial"] == cli_common.STATE_PARTIAL
        verdicts = node_json(
            """
            const row = surface.modes.find((m) => m.supports_detach)
            const partial = surface.dispatcher.states.partial
            const payload = {state: partial, exit: 0, artifacts: [], next: null}
            const finished = T.terminalResult(
              {code: surface.dispatcher.exit_codes.ok, argv: ["uv"], stdout: "",
               stderr: "", result: payload, resultRaw: null, truncated: false,
               banner: {}, aborted: false, timedOut: false, spawnError: null},
              {anchor: "/anchor", surface, values: null},
            )
            // Hypothetical exit 3 carrying the word: the completeness test
            // keys off the needs-human word alone, so it is not "incomplete".
            const held = T.terminalResult(
              {code: surface.dispatcher.exit_codes.needs_human, argv: ["uv"],
               stdout: "", stderr: "", result: {...payload, exit: 3},
               resultRaw: null, truncated: false, banner: {}, aborted: false,
               timedOut: false, spawnError: null},
              {anchor: "/anchor", surface,
               values: {word: row.name, plan: "p.md", question: "",
                        extraFlags: []}},
            )
            emit({
              defined: typeof partial === "string" && partial.length > 0,
              owes: T.rowNeedsInstructions(
                row, {state: partial, next: null}, surface),
              ok: finished.ok,
              state: finished.state,
              next: finished.next,
              message: held.message,
              phase: row.phase,
            })
            """,
            built_package,
        )
        assert verdicts["defined"] is True
        assert verdicts["owes"] is False
        assert verdicts["ok"] is True
        assert verdicts["state"] == cli_common.STATE_PARTIAL
        assert verdicts["next"] is None
        text = surface["needs_human_message"]
        assert _filled(text["phase_incomplete"], phase=verdicts["phase"]) not in (
            verdicts["message"]
        )
        assert _filled(text["phase_known"], phase=verdicts["phase"]) in (
            verdicts["message"]
        )


# ===========================================================================
# The host's own file sigil
# ===========================================================================

class TestPlanSigil:
    def test_one_leading_at_sigil_is_stripped_from_the_plan_path(
        self, built_package, tmp_path
    ):
        """`@` is how a user names a file on this host, and it reaches the model.

        Measured 2026-09-16, the argument text was `--review-plan
        @plans/simple-3d-racing-game.md --quick`; that run's model stripped the
        sigil on its own initiative and nothing made it. Left on, the path
        resolves to `<workspace>/@plans/…` and the dispatcher exits 1 with "Plan
        file not found", naming a path whose leading character nothing explains.

        One, and only at the front: `@` is legal anywhere else in a path, and a
        bare `"@"` keeps its sigil so the positional still reaches the
        dispatcher and the refusal names what was typed.
        """
        anchor = json.dumps(str(tmp_path))
        paths = node_json(
            f"""
            const anchor = {anchor}
            emit({{
              sigil: T.normalizePlan("@plans/x.md", anchor),
              plain: T.normalizePlan("plans/x.md", anchor),
              doubled: T.normalizePlan("@@plans/x.md", anchor),
              absolute: T.normalizePlan("@/abs/x.md", anchor),
              home: T.normalizePlan("@~/x.md", anchor),
              inner: T.normalizePlan("plans/@team/x.md", anchor),
              bare: T.normalizePlan("@", anchor),
              empty: T.normalizePlan("", anchor),
            }})
            """,
            built_package,
        )
        assert paths["sigil"] == paths["plain"] == str(tmp_path / "plans" / "x.md")
        assert paths["doubled"] == str(tmp_path / "@plans" / "x.md")
        assert paths["absolute"] == "/abs/x.md"
        assert paths["home"] == str(Path.home() / "x.md")
        assert paths["inner"] == str(tmp_path / "plans" / "@team" / "x.md")
        assert paths["bare"] == str(tmp_path / "@")
        assert paths["empty"] == ""

    def test_the_plan_property_says_so(self, built_package):
        """A model reading only the schema has to know, or it sends the sigil."""
        described = node_json(
            "emit(T.toolArgs(surface).plan.description)", built_package
        )
        assert "@" in described

    def test_the_sigil_never_reaches_the_dispatcher(self, built_package, uv_stub):
        """End to end: what `execute` composes carries the stripped path."""
        launch = {
            "exit": 0,
            "stdout": ["run_id: R", "log: /l",
                       'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}'],
        }
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],'
            '"next":null}']}
        result, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "@plans/x.md", "question": "",
             "extra_flags": []},
            [launch, done],
        )
        argv = _dispatcher_argv(calls[0])
        # The sigil off, nothing resolved: the user's own spelling reaches the
        # dispatcher (issue #15), and the child runs in the anchor.
        assert argv[1] == "plans/x.md"
        assert not any(token.startswith("@") for token in argv)


class TestPlanSpelling:
    """Issue #15 (2026-10-02): the dispatcher received the anchor-resolved path,
    so every next command printed it absolute although the user typed a relative
    one. The launch now carries the user's spelling; the child's cwd is the anchor."""

    def test_the_spelling_helper_strips_the_sigil_and_resolves_nothing(self, built_package):
        paths = node_json(
            """
            emit({
              relative: T.planSpelling("plans/x.md"),
              sigil: T.planSpelling("@plans/x.md"),
              dotted: T.planSpelling("./plans/../plans/x.md"),
              absolute: T.planSpelling("/abs/x.md"),
              bare: T.planSpelling("@"),
              empty: T.planSpelling(""),
            })
            """,
            built_package,
        )
        assert paths == {"relative": "plans/x.md", "sigil": "plans/x.md",
                         "dotted": "./plans/../plans/x.md", "absolute": "/abs/x.md",
                         "bare": "@", "empty": ""}

    def test_a_continuation_of_the_same_plan_keeps_the_typed_spelling(
        self, built_package, uv_stub, tmp_path
    ):
        absolute = str(tmp_path / "plans" / "x.md")
        launch = {"exit": 0, "stdout": [
            "run_id: R1", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        first = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":'
            + json.dumps(f"uv run -- python multi_llm.py review-plan {word(absolute)} "
                         "--reaggregate --host opencode") + "}"]}
        second_launch = {"exit": 0, "stdout": [
            "run_id: R2", "log: /l2", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}
        _, calls = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "plans/x.md", "question": "",
             "extra_flags": []},
            [launch, first, second_launch, done],
        )
        argvs = [_dispatcher_argv(call) for call in calls]
        launches = [argv for argv in argvs if "--detach" in argv]
        polls = [argv for argv in argvs if "--run-id" in argv]
        assert [argv[1] for argv in launches] == ["plans/x.md", "plans/x.md"]
        assert all(argv[1] == absolute for argv in polls)


from tests.support.write_orchestrators import (  # noqa: E402
    orchestrator_repo,  # noqa: F401 - the repo fixture
)


@pytest.fixture
def host_path() -> str:
    """``PATH`` as the session had it, taken before ``repo`` narrows it to
    the mock runner's (node lives elsewhere)."""
    return os.environ.get("PATH", "")


class TestResumeCommand:
    """Issue #5: a blocked write phase leaves the user a command they can type.

    The dispatcher builds the host-spelled `--resume` command
    (`util next-command --blocked`); this plugin only asks and relays it."""

    IMPLEMENT = {"mode": "implement", "plan": "plans/x.md", "question": "",
                 "extra_flags": []}

    LAUNCH = {"exit": 0, "stdout": [
        "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
    BLOCKED = {"exit": 3, "stdout": [
        'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,"artifacts":[],'
        '"next":null,"error":"batch 0 refused"}']}

    def _resume_calls(self, uv_stub):
        path = Path(str(uv_stub.log_path) + ".resume")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def test_the_result_carries_it_and_the_message_says_how_to_use_it(
        self, built_package, uv_stub
    ):
        result, calls = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED])
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        assert result["resume_command"] == "/multi-llm --implement plans/x.md --resume"
        assert result["message"].endswith(surface["needs_human_message"]["resume"])
        assert result.get("next") is None
        assert len(calls) == 2  # the launch and the poll: nothing re-ran

    def test_it_asks_with_the_users_spelling_the_word_and_the_host(
        self, built_package, uv_stub
    ):
        uv_stub.run(built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED])
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        resume = surface["dispatcher"]["resume"]
        (asked,) = self._resume_calls(uv_stub)
        assert _dispatcher_argv(asked) == resume["argv"] + [
            "plans/x.md", resume["option"], "implement",
            surface["dispatcher"]["host_option"], surface["host"]]

    def test_the_agent_facing_option_does_not_read_as_a_command(
        self, built_package, uv_stub
    ):
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED])
        human = result["options"][-1]["human"]
        assert human.startswith("(a note to you, not a command")
        assert all("resume_command" not in option for option in result["options"])

    def test_only_an_exit_3_asks(self, built_package, uv_stub):
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}
        result, _ = uv_stub.run(built_package, self.IMPLEMENT, [self.LAUNCH, done])
        assert "resume_command" not in result
        assert self._resume_calls(uv_stub) == []

    def test_a_failed_lookup_leaves_the_result_as_it_was(self, built_package, uv_stub):
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED],
            extra_env={"STUB_RESUME_FAIL": "1"})
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        assert "resume_command" not in result
        assert not result["message"].endswith(surface["needs_human_message"]["resume"])
        assert result["state"] == surface["dispatcher"]["states"]["needs_human"]

    def test_a_surface_without_the_entry_skips_the_lookup(self, built_package, uv_stub):
        """Additive within schema v5: an older surface only loses the command."""
        assert "resume" in json.loads(
            (built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))["dispatcher"]
        out = node_json(
            """
            const bare = structuredClone(surface)
            delete bare.dispatcher.resume
            emit(await T.fetchResumeCommand({
              values: { word: "implement", plan: "/a/x.md", planArg: "x.md" },
              surface: bare, env: {}, uv: "/nonexistent", anchor: "/tmp",
            }))
            """,
            built_package,
        )
        assert out is None

    def _answers_step(self):
        """A `user_resume` carrying a stop's answers, spelled by the real
        Python (`next_phase.phase_command`, `render_resume_answers`)."""
        sys.path.insert(0, str(SKILL_ROOT))
        from utils import next_phase

        flag_sets = [
            ["--resume", "--human-task", "T002=done", "--human-task", "T005=skip"],
            ["--resume", "--human-task", "T005=skip"],
        ]
        answers = [
            {"command": next_phase.phase_command(
                "plans/x.md", "opencode", "package", "implement", *flags),
             "flags": flags, "why": f"way {index}"}
            for index, flags in enumerate(flag_sets)
        ]
        return {"flags": ["--resume"], "answers": answers,
                "answers_text": next_phase.render_resume_answers(answers)}

    def test_the_resume_and_the_stops_answers_lead_the_options(
        self, built_package, uv_stub,
    ):
        """Fix round 14 (live run 5, OpenCode stop fix 01 and accept 02): the
        first option replayed `--human-task` answers beside a plain
        `resume_command`, and a first stop's `message` and `options` offered
        only the bare resume, the answers sitting in `error`."""
        step = self._answers_step()
        resume_line = {"exit": 3, "stdout": [
            "      resume with: uv run -- python multi_llm.py implement "
            "plans/x.md --host opencode --detach --resume",
            'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,"artifacts":[],'
            '"next":null,"error":"batch 0 refused"}']}
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, resume_line],
            extra_env={"STUB_RESUME_EXTRA": json.dumps(step)})
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        assert result["resume_command"] == "/multi-llm --implement plans/x.md --resume"
        calls = [option["args"] for option in result["options"] if "args" in option]
        assert calls[0] == dict(self.IMPLEMENT, extra_flags=["--resume"])
        assert calls[1:] == [dict(self.IMPLEMENT, extra_flags=answer["flags"])
                             for answer in step["answers"]]
        assert len(calls) == 1 + len(step["answers"])
        assert "human" in result["options"][-1] and "args" not in result["options"][-1]
        assert result["resume_answers"] == [
            {"command": answer["command"], "why": answer["why"]}
            for answer in step["answers"]]
        clause = surface["needs_human_message"]["answers"].replace(
            "{answers}", step["answers_text"])
        assert result["message"].endswith(clause)
        assert list(result)[:5] == [
            "ok", "state", "user_next_step", "resume_command", "resume_answers"]

    def test_a_composites_inner_resume_leads_with_its_own_calls(
        self, built_package, uv_stub,
    ):
        """plans/improve-plan-and-improve-code.md §2.6: `--blocked
        improve-plan` answers with apply-suggestions' own resume when the stop
        is inside it, and `user_resume.mode` names it. Built from the word
        asked about, an answer would become an `improve-plan` call carrying
        `--human-task`, which the composite's parser rejects."""
        sys.path.insert(0, str(SKILL_ROOT))
        from utils import next_phase

        call = dict(self.IMPLEMENT, mode="improve-plan")
        flags = ["--resume", "--human-task", "apply-batch-1=skip"]
        answers = [{
            "command": next_phase.phase_command(
                "plans/x.md", "opencode", "package", "apply-suggestions", *flags),
            "flags": flags, "why": "leave batch 1 as it stands"}]
        command = next_phase.phase_command(
            "plans/x.md", "opencode", "package", "apply-suggestions", "--resume")
        step = {"phase": "apply-suggestions", "mode": "apply-suggestions",
                "flags": ["--resume"], "answers": answers,
                "answers_text": next_phase.render_resume_answers(answers)}
        result, _ = uv_stub.run(
            built_package, call, [self.LAUNCH, self.BLOCKED],
            extra_env={"STUB_RESUME_COMMAND": command,
                       "STUB_RESUME_EXTRA": json.dumps(step)})
        asked = [argv[argv.index("--blocked") + 1] for argv in self._resume_calls(uv_stub)]
        assert asked == ["improve-plan"]
        assert result["resume_command"] == command
        calls = [option["args"] for option in result["options"] if "args" in option]
        inner = dict(call, mode="apply-suggestions")
        assert calls[:2] == [dict(inner, extra_flags=["--resume"]),
                             dict(inner, extra_flags=flags)]
        assert not any(c["mode"] == "improve-plan" and "--human-task" in c["extra_flags"]
                       for c in calls)
        assert result["resume_answers"] == [
            {"command": answers[0]["command"], "why": answers[0]["why"]}]

    def test_with_no_mode_the_asked_word_builds_the_calls(self, built_package, uv_stub):
        """An older lookup with no `mode`: the word asked about, as before."""
        call = dict(self.IMPLEMENT, mode="improve-plan")
        result, _ = uv_stub.run(
            built_package, call, [self.LAUNCH, self.BLOCKED],
            extra_env={"STUB_RESUME_EXTRA": json.dumps({"flags": ["--resume"]})})
        calls = [option["args"] for option in result["options"] if "args" in option]
        assert calls[0] == dict(call, extra_flags=["--resume"])

    def test_the_plain_resume_carries_what_it_does(self, built_package, uv_stub):
        """Fix round 22 (live run 9, OpenCode accept 01): the plain resume had
        no why and the message said "once the cause above is fixed". The
        stop's own why (`user_resume.why`) is `resume_why` and fills the
        message's resume clause."""
        why = ("runs the tasks that can run; T005 stays refused until "
               "driver.write_paths changes (T006 waits on it)")
        step = dict(self._answers_step(), why=why)
        resume_line = {"exit": 3, "stdout": [
            "      resume with: uv run -- python multi_llm.py implement "
            "plans/x.md --host opencode --detach --resume",
            'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,"artifacts":[],'
            '"next":null,"error":"batch 0 refused"}']}
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, resume_line],
            extra_env={"STUB_RESUME_EXTRA": json.dumps(step)})
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        text = surface["needs_human_message"]
        assert result["resume_why"] == why
        assert text["resume_why"].replace("{why}", why) in result["message"]
        assert text["resume"] not in result["message"]
        assert list(result)[:6] == [
            "ok", "state", "user_next_step", "resume_command", "resume_why",
            "resume_answers"]

    def test_the_written_section_is_the_way_forward(self, built_package, uv_stub):
        """Fix round 24 (live run 10, OpenCode stop 06: "Options (pick one…)
        1. Call multi_llm with …"): the lookup's section is
        `resume_markdown`, and the message's clause says to copy it in place
        of the resume and answers clauses."""
        sys.path.insert(0, str(SKILL_ROOT))
        from utils import next_phase

        why = "runs the tasks that can run; keeps the 4 tasks already done"
        step = dict(self._answers_step(), why=why)
        step["markdown"] = next_phase.render_resume_markdown(
            "implement", "/multi-llm --implement plans/x.md --resume", why,
            step["answers"])
        resume_line = {"exit": 3, "stdout": [
            "      resume with: uv run -- python multi_llm.py implement "
            "plans/x.md --host opencode --detach --resume",
            'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,"artifacts":[],'
            '"next":null,"error":"batch 0 refused"}']}
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, resume_line],
            extra_env={"STUB_RESUME_EXTRA": json.dumps(step)})
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        text = surface["needs_human_message"]
        assert result["resume_markdown"] == step["markdown"]
        assert result["message"].endswith(text["resume_markdown"])
        assert step["answers_text"] not in result["message"]
        assert text["resume_why"].replace("{why}", why) not in result["message"]
        assert list(result)[:7] == [
            "ok", "state", "user_next_step", "resume_command", "resume_why",
            "resume_answers", "resume_markdown"]

    #: A stop's line as recorded, and without the section's ways forward.
    STOP_LINE = (
        "implement stopped at T005: refused before it was dispatched. Not "
        "run: T006. To go on (your call): remove or narrow the deny rule "
        "`src/vendor/**` in driver.write_paths, then resume this phase; if "
        "not, skip T005: add --human-task T005=skip to the resume command.")
    STOP_LINE_BESIDE = (
        "implement stopped at T005: refused before it was dispatched. Not "
        "run: T006. To go on (your call): remove or narrow the deny rule "
        "`src/vendor/**` in driver.write_paths, then resume this phase.")

    def _stop_with_section(self, built_package, uv_stub, error, **extra):
        sys.path.insert(0, str(SKILL_ROOT))
        from utils import next_phase

        why = "runs the tasks that can run; keeps the 4 tasks already done"
        step = dict(self._answers_step(), why=why, **extra)
        step.setdefault("markdown", next_phase.render_resume_markdown(
            "implement", "/multi-llm --implement plans/x.md --resume", why,
            step["answers"]))
        resume_line = {"exit": 3, "stdout": [
            "      resume with: uv run -- python multi_llm.py implement "
            "plans/x.md --host opencode --detach --resume",
            "MULTI_LLM_RESULT: " + json.dumps({
                "state": "needs-human", "exit": 3, "artifacts": [],
                "next": None, "error": error})]}
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, resume_line],
            extra_env={"STUB_RESUME_EXTRA": json.dumps(step)})
        return result

    def test_the_error_beside_the_section_names_no_answer(
        self, built_package, uv_stub,
    ):
        """Fix round 28 (live run 12 #5): the hosts relayed the whole `error`
        line, whose "To go on (your call): … --human-task T005=skip …"
        restated the section's answers. With the section lifted, `error`,
        `result.error` and the line the message quotes are
        the lookup's `error_beside_section`, while the error is the line the
        lookup read off the stop's record."""
        result = self._stop_with_section(
            built_package, uv_stub, self.STOP_LINE,
            error_line=self.STOP_LINE, error_beside_section=self.STOP_LINE_BESIDE)
        assert result["error"] == self.STOP_LINE_BESIDE
        assert result["result"]["error"] == self.STOP_LINE_BESIDE
        assert f'"{self.STOP_LINE_BESIDE}"' in result["message"]
        assert self.STOP_LINE not in result["message"]
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        assert result["message"].endswith(
            surface["needs_human_message"]["resume_markdown"])
    def test_an_error_the_record_does_not_describe_keeps_its_own_line(
        self, built_package, uv_stub,
    ):
        other = "implement stopped at T009: the batch was refused."
        result = self._stop_with_section(
            built_package, uv_stub, other,
            error_line=self.STOP_LINE, error_beside_section=self.STOP_LINE_BESIDE)
        assert result["error"] == other
        assert result["result"]["error"] == other

    def test_without_a_section_the_error_stays_whole(self, built_package, uv_stub):
        result = self._stop_with_section(
            built_package, uv_stub, self.STOP_LINE, markdown=["not text"],
            error_line=self.STOP_LINE, error_beside_section=self.STOP_LINE_BESIDE)
        assert "resume_markdown" not in result
        assert result["error"] == self.STOP_LINE

    def test_a_manual_gate_stop_relays_the_gate_beside_its_section(
        self, built_package, uv_stub, host_path, repo, capsys,
    ):
        """The merge of fix round 28: implement's manual-task gate recorded
        no line beside its section, so this plugin relayed "To go on: …
        --human-task T001=done" beside a `resume_markdown` giving the same
        command. Driven on the real path: the executor's stop and the real
        `util next-command --blocked` lookup, handed over as it answered."""
        from tests.support.write_orchestrators import IMPLEMENT_WRITE_IDS, _seed_generate_tasks
        from tests.support.main_runs import _clean_env, _run
        from tests.support.manual_gate import _manual

        _clean_env(repo.monkeypatch)
        _seed_generate_tasks(repo)
        _manual(repo, "T001")
        repo.monkeypatch.setenv("MOCK_LLM_WRITE_IDS", IMPLEMENT_WRITE_IDS)
        code, _out, err, stopped = _run([
            "implement", str(repo.plan), "--yes", "--exec-subagents",
            "--host", "opencode"], capsys)
        assert code == 3, err
        code, _out, err, lookup = _run([
            "util", "next-command", str(repo.plan), "--blocked", "implement",
            "--host", "opencode"], capsys)
        assert code == 0, err
        step = dict(lookup["user_resume"])
        command = step.pop("command")
        step.pop("phase")
        repo.monkeypatch.setenv("PATH", host_path)
        resume_line = {"exit": 3, "stdout": [
            "MULTI_LLM_RESULT: " + json.dumps({
                "state": "needs-human", "exit": 3, "artifacts": [],
                "next": None, "error": stopped["error"]})]}
        result, _ = uv_stub.run(
            built_package, self.IMPLEMENT, [self.LAUNCH, resume_line],
            extra_env={"STUB_RESUME_COMMAND": command,
                       "STUB_RESUME_EXTRA": json.dumps(step)})
        beside = result["error"]
        assert "--human-task" not in beside, beside
        assert beside.startswith(
            "implement ran nothing: 2 code tasks wait on manual task T001"), beside
        assert result["result"]["error"] == beside
        assert f'"{beside}"' in result["message"]
        assert "--human-task" not in result["message"].split("`resume_markdown`")[0]
        assert result["resume_markdown"].count("--human-task T001=done") == 1
        # Fix round 29 (review of round 28 #1): and the user's decline.
        assert result["resume_markdown"].count("--human-task T001=skip") == 1
        calls = [option["args"] for option in result["options"] if "args" in option]
        assert [call["extra_flags"] for call in calls[:2]] == [
            ["--resume", "--human-task", "T001=done"],
            ["--resume", "--human-task", "T001=skip"]]

    def test_the_plugin_spells_none_of_the_lookup(self, built_package):
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        resume = surface["dispatcher"]["resume"]
        source = (REPO_ROOT / "packaging" / "opencode" / "src" / "index.mjs").read_text(encoding="utf-8")
        for word in [*resume["argv"], resume["option"]]:
            assert f'"{word}"' not in source, word


#: Every phase the surface knows, read from the surface (never retyped), so a
#: phase added later is covered the day it lands. The commit modes take no
#: plan (a typed one is refused before any spawn): their run is named by its
#: pinned range, which `TestACommitRunIsNamedByItsPinnedRange` holds.
REVS_KIND = pkg_build.cli_surface()["positional_kinds"]["revs"]
PHASE_ROWS = [row for row in pkg_build.cli_surface()["modes"]
              if row.get("phase") and REVS_KIND not in row["positionals"]]
RANGE_ROWS = [row for row in pkg_build.cli_surface()["modes"]
              if REVS_KIND in row["positionals"]]


class TestTheTypedPlanSurvivesEveryFailure:
    """Racing re-run 3 (2026-10-05, codex 06): a tool call the route handed back
    named the plan absolutely, the model sent it back as given, and the run's
    failure came back with a `resume_command` carrying the absolute path for a
    plan the user typed relative. Every phase, and every tool call this route
    hands back (`next`, `abort_command`, `options`), keeps the plan as typed."""

    PLAN = "plans/p.md"
    LAUNCH = {"exit": 0, "stdout": [
        "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}

    def _args(self, row):
        takes_question = "<question>" in row["positionals"]
        return {"mode": row["name"], "plan": self.PLAN,
                "question": "why?" if takes_question else "", "extra_flags": []}

    def _failed(self, row, absolute):
        prefix = "uv run --frozen --no-dev --project /skill -- python /skill/multi_llm.py"
        body = {"mode": row["name"], "phase": row["phase"], "state": "needs-human",
                "exit": 3, "artifacts": [], "next": None}
        return {"exit": 3, "stdout": [
            f"      resume with: {prefix} {row['name']} {word(absolute)} --host opencode "
            "--detach --yes --resume",
            "MULTI_LLM_RESULT: " + json.dumps(body)]}

    @pytest.mark.parametrize("row", PHASE_ROWS, ids=[row["name"] for row in PHASE_ROWS])
    def test_a_failed_phase_resumes_with_the_plan_as_typed(
        self, built_package, uv_stub, tmp_path, row
    ):
        absolute = str(tmp_path / "plans" / "p.md")
        result, _ = uv_stub.run(built_package, self._args(row),
                                [self.LAUNCH, self._failed(row, absolute)])
        assert self.PLAN in result["resume_command"]
        assert absolute not in result["resume_command"]
        assert result["user_next_step"] is None
        for option in result["options"]:
            if "args" in option:
                assert option["args"]["plan"] == self.PLAN, option
        assert absolute not in result["output"]

    @pytest.mark.parametrize("row", PHASE_ROWS, ids=[row["name"] for row in PHASE_ROWS])
    def test_a_stopped_run_hands_back_its_abort_with_the_plan_as_typed(
        self, built_package, uv_stub, tmp_path, row
    ):
        live = {"exit": 2, "stdout": [
            'MULTI_LLM_RESULT: {"state":"running","exit":2,"artifacts":[],"next":null}']}
        aborted = {"exit": 0, "stdout": [
            "aborted", 'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
            '"artifacts":[],"next":null}']}
        result, calls = uv_stub.run(
            built_package, self._args(row), [self.LAUNCH, live, aborted],
            extra_env={"MLLM_TEST_POLL_BUDGET_MS": "1"})
        assert result["ok"] is False and result["run_id"] == "R"
        assert result["abort_command"]["args"]["plan"] == self.PLAN
        # Inside the plugin the abort it dispatched still names the file absolutely.
        abort = [_dispatcher_argv(c) for c in calls if "--abort" in _dispatcher_argv(c)]
        assert abort and abort[0][1] == str(tmp_path / "plans" / "p.md")

    def test_an_unfollowed_next_names_the_plan_as_typed(
        self, built_package, uv_stub, tmp_path
    ):
        absolute = str(tmp_path / "plans" / "p.md")
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":'
            + json.dumps(f"uv run -- python multi_llm.py generate-tasks {word(absolute)}")
            + "}"]}
        result, _ = uv_stub.run(
            built_package, {"mode": "review-plan", "plan": self.PLAN, "question": "",
                            "extra_flags": []}, [self.LAUNCH, done])
        assert result["next"]["args"]["plan"] == self.PLAN
        assert absolute not in result["next"]["human"]


# ===========================================================================
# The commit modes' range (plans/review-commits.md §2.9, "Tool routes")
# ===========================================================================

from utils import commit_range as range_mod  # noqa: E402

REVS_SHAPE = pkg_build.cli_surface()["revs"]
FULL_BASE = "a1b2c3d4e5f6" + "0" * 28
FULL_HEAD = "e4f5a6b7c8d9" + "1" * 28
PINNED = "a1b2c3d4e5f6..e4f5a6b7c8d9"
BRIEF = "plans/commit-reviews/a1b2c3d4e5f6-e4f5a6b7c8d9.md"
ROOT_BRIEF = "plans/commit-reviews/root-e4f5a6b7c8d9.md"
PHRASE = "last 2 commits"
RESULT_DONE = 'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}'


def _range_record(*, base=FULL_BASE, brief=BRIEF) -> dict:
    """The launch's result-line ``commit_range``, built and rendered by the
    owner (``utils/commit_range.py``) as the front door builds it, the block it
    printed riding along as ``lines``."""
    commits = (
        range_mod.Commit(sha=FULL_HEAD, date="2026-10-24", ct=2, subject="Second",
                         author="a", merge=False),
        range_mod.Commit(sha="c3d4e5f6a7b8" + "2" * 28, date="2026-10-23", ct=1,
                         subject="First", author="a", merge=False),
    )
    cr = range_mod.CommitRange(base=base, head=FULL_HEAD, commits=commits,
                               phrase=PHRASE, window=None, kind="last")
    size = range_mod.RangeSize.of(2, 3, 10, 2)
    record = range_mod.result_payload(cr, size=size, brief=brief, brief_on_disk=True)
    record[REVS_SHAPE["lines_key"]] = range_mod.render_commit_block(cr, size=size)
    return record


def _commit_launch(record=None, mode="review-commits") -> dict:
    record = _range_record() if record is None else record
    return {"exit": 0, "stdout": [
        *record[REVS_SHAPE["lines_key"]], "[COMMIT_BRIEF] " + str(record["brief"]),
        "run_id: R", "log: /l",
        "MULTI_LLM_RESULT: " + json.dumps({
            "mode": mode, "state": "done", "exit": 0, "artifacts": [], "next": None,
            REVS_SHAPE["range_key"]: record})]}


def _range_call(mode="review-commits", revs=PHRASE, **extra) -> dict:
    call = {"mode": mode, "revs": revs, "plan": "", "question": "", "extra_flags": []}
    call.update(extra)
    return call


_PLAIN_LAUNCH = {"exit": 0, "stdout": ["run_id: R", "log: /l", RESULT_DONE]}
_DONE = {"exit": 0, "stdout": [RESULT_DONE]}


class TestTheCommitModesRange:
    """`revs` is the commit modes' one range argument: composed right after the
    mode word, never resolved as a file, and `plan` keeps one meaning."""

    @pytest.mark.parametrize("row", RANGE_ROWS, ids=[row["name"] for row in RANGE_ROWS])
    @pytest.mark.parametrize("revs", ["", PHRASE])
    def test_a_plan_on_a_commit_mode_is_refused_before_any_spawn(
        self, built_package, uv_stub, row, revs
    ):
        result, calls = uv_stub.run(
            built_package, _range_call(row["name"], revs, plan="docs/x.md"), [_DONE])
        assert calls == []
        assert result["ok"] is False and result["state"] == "error"
        assert result["message"] == REVS_SHAPE["plan_refusal"].replace(
            "{mode}", row["name"])
        assert '"revs"' in result["message"]
        assert "--context-plan" in result["message"]

    @pytest.mark.parametrize("revs, words", [
        (PHRASE, ["last", "2", "commits"]),
        ("-2", ["-2"]),
        (PINNED, [PINNED]),
        ("  this   branch ", ["this", "branch"]),
        ("", []),
        ("plans/commit reviews/root-e4f5a6b7c8d9.md",
         ["plans/commit reviews/root-e4f5a6b7c8d9.md"]),
        # A word inside it starting with one "-" is the path's, not a flag.
        ("plans/commit reviews -old/root-e4f5a6b7c8d9.md",
         ["plans/commit reviews -old/root-e4f5a6b7c8d9.md"]),
    ])
    def test_revs_reaches_the_argv_right_after_the_mode(
        self, built_package, uv_stub, revs, words
    ):
        surface = pkg_build.cli_surface()
        _, calls = uv_stub.run(built_package, _range_call(revs=revs),
                               [_PLAIN_LAUNCH, _DONE])
        assert _dispatcher_argv(calls[0]) == (
            ["review-commits", *words, *surface["baked_flags"], surface["detach_flag"]])

    def test_a_left_out_revs_is_head(self, built_package, uv_stub):
        surface = pkg_build.cli_surface()
        call = _range_call()
        del call["revs"]
        _, calls = uv_stub.run(built_package, call, [_PLAIN_LAUNCH, _DONE])
        assert _dispatcher_argv(calls[0]) == (
            ["review-commits", *surface["baked_flags"], surface["detach_flag"]])

    @pytest.mark.parametrize("revs", ["--quick", "last 2 --internal-worker", "-2h",
                                      "--2", "- 2",
                                      # Kept whole as a brief path, yet refused.
                                      "HEAD~3..HEAD --context-plan docs/x.md"])
    def test_a_flag_inside_revs_is_refused(self, built_package, uv_stub, revs):
        result, calls = uv_stub.run(built_package, _range_call(revs=revs), [_DONE])
        flag = next(word for word in revs.split() if word.startswith("-"))
        assert calls == [] and result["state"] == "error"
        assert f'"revs" holds "{flag}"' in result["message"]

    def test_a_range_on_a_mode_that_takes_none_is_refused(self, built_package, uv_stub):
        result, calls = uv_stub.run(
            built_package, {"mode": "review-plan", "revs": PHRASE, "plan": "p.md",
                            "question": "", "extra_flags": []}, [_DONE])
        assert calls == [] and '"revs" must be ""' in result["message"]

    @pytest.mark.parametrize("revs", [2, None, ["last", "2"]])
    def test_revs_must_be_a_string(self, built_package, uv_stub, revs):
        result, calls = uv_stub.run(built_package, _range_call(revs=revs), [_DONE])
        assert calls == [] and result["message"].startswith('"revs" must be a string')

    def test_the_range_shaped_worked_example_dispatches_its_context_plan(
        self, built_package, uv_stub
    ):
        surface = pkg_build.cli_surface()
        block = surface["tool_description"].split("\nExamples:\n", 1)[1]
        (example,) = [json.loads(line) for line in block.splitlines()
                      if '"revs"' in line]
        assert example["plan"] == "" and example["revs"] == PHRASE
        _, calls = uv_stub.run(built_package, example, [_PLAIN_LAUNCH, _DONE])
        assert _dispatcher_argv(calls[0]) == (
            [example["mode"], "last", "2", "commits", *surface["baked_flags"],
             surface["detach_flag"], "--context-plan", "docs/x.md"])


class TestACommitRunIsNamedByItsPinnedRange:
    """Every tool call this plugin builds for a commit run (the abort, the
    `--blocked` lookup and its options) names the range the launch pinned (the
    result line's `commit_range`), never the phrase the call typed."""

    LIVE = {"exit": 2, "stdout": [
        'MULTI_LLM_RESULT: {"state":"running","exit":2,"artifacts":[],"next":null}']}
    ABORTED = {"exit": 0, "stdout": [
        "aborted", 'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
        '"artifacts":[],"next":null}']}

    def _stopped(self, built_package, uv_stub, row, record=None):
        return uv_stub.run(
            built_package, _range_call(row["name"]),
            [_commit_launch(record, row["name"]), self.LIVE, self.ABORTED],
            extra_env={"MLLM_TEST_POLL_BUDGET_MS": "1"})

    @pytest.mark.parametrize("row", RANGE_ROWS, ids=[row["name"] for row in RANGE_ROWS])
    def test_a_stopped_run_hands_back_its_abort_by_the_pinned_range(
        self, built_package, uv_stub, tmp_path, row
    ):
        result, calls = self._stopped(built_package, uv_stub, row)
        assert result["ok"] is False and result["run_id"] == "R"
        assert result["abort_command"]["args"]["plan"] == PINNED
        assert PHRASE not in json.dumps(result["abort_command"])
        # Inside the plugin the abort it dispatched names the brief absolutely.
        abort = [_dispatcher_argv(c) for c in calls if "--abort" in _dispatcher_argv(c)]
        assert abort and abort[0][1] == str(tmp_path / BRIEF)

    def test_a_root_range_is_named_by_its_brief(self, built_package, uv_stub):
        result, _ = self._stopped(built_package, uv_stub, RANGE_ROWS[0],
                                  _range_record(base=None, brief=ROOT_BRIEF))
        assert result["abort_command"]["args"]["plan"] == ROOT_BRIEF

    @pytest.mark.parametrize("row", RANGE_ROWS, ids=[row["name"] for row in RANGE_ROWS])
    def test_a_failed_run_is_asked_about_by_its_brief(
        self, built_package, uv_stub, row
    ):
        failed = {"exit": 3, "stdout": ["MULTI_LLM_RESULT: " + json.dumps({
            "mode": row["name"], "phase": row["phase"], "state": "needs-human",
            "exit": 3, "artifacts": [], "next": None, "error": "stopped"})]}
        result, _ = uv_stub.run(
            built_package, _range_call(row["name"]),
            [_commit_launch(mode=row["name"]), failed],
            extra_env={"STUB_RESUME_EXTRA": json.dumps({"flags": ["--resume"]})})
        (asked,) = [json.loads(line) for line in Path(
            str(uv_stub.log_path) + ".resume").read_text(encoding="utf-8").splitlines()]
        dispatcher = _dispatcher_argv(asked)
        assert dispatcher[2] == BRIEF and dispatcher[3:5] == ["--blocked", row["name"]]
        assert result["resume_command"]
        assert result["options"][0]["args"] == {
            "mode": row["name"], "revs": PINNED, "plan": "", "question": "",
            "extra_flags": ["--resume"]}
        assert PHRASE not in json.dumps(result["options"])

    def test_a_status_call_naming_the_pinned_range_passes_it_on(
        self, built_package, uv_stub
    ):
        surface = pkg_build.cli_surface()
        call = {"mode": "status", "plan": PINNED, "question": "",
                "extra_flags": [*surface["dispatcher"]["poll"][1:], "--run-id", "R"]}
        _, calls = uv_stub.run(built_package, call, [_DONE])
        assert _dispatcher_argv(calls[0])[:2] == ["status", PINNED]

    def test_a_launch_that_pinned_nothing_asks_nothing(self, built_package, uv_stub):
        refused = {"exit": 3, "stdout": [
            "[RANGE_UNRECOGNIZED] last 2 comits",
            'MULTI_LLM_RESULT: {"mode":"review-commits","state":"needs-human",'
            '"exit":3,"artifacts":[],"next":null,"error":"[RANGE_UNRECOGNIZED]"}']}
        result, _ = uv_stub.run(built_package, _range_call(revs="last 2 comits"),
                                [refused])
        resume = Path(str(uv_stub.log_path) + ".resume")
        assert not resume.exists() or not resume.read_text(encoding="utf-8").strip()
        assert result["state"] == "needs-human" and "commit_blocks" not in result


class TestACommitFollowUpMapsBackToRevs:
    @pytest.mark.parametrize("tail, revs, extra", [
        ("-2 --quick", "-2", ["--quick"]),
        ("last 2 commits", PHRASE, []),
        ("--quick -2", "", ["--quick", "-2"]),
        (PINNED + " --focus 'x y' --context-plan docs/x.md --host opencode --yes",
         PINNED, ["--focus", "x y", "--context-plan", "docs/x.md"]),
        ("'plans/commit reviews/root-e4f5a6b7c8d9.md'",
         "plans/commit reviews/root-e4f5a6b7c8d9.md", []),
    ])
    def test_the_parse_follows_the_dispatchers_split(
        self, built_package, tail, revs, extra
    ):
        got = node_json(f"""
        const parsed = T.parseDispatcherCommand(
          {json.dumps("uv run -- python /s/multi_llm.py review-commits " + tail)},
          surface)
        emit({{parsed, spelled: T.userSpelling(parsed, surface)}})
        """, built_package)
        assert got["parsed"] == {"mode": "review-commits", "revs": revs, "plan": "",
                                 "question": "", "extra_flags": extra}
        assert got["spelled"].startswith("/multi-llm --review-commits")

    def test_an_unfollowed_next_comes_back_as_a_range_call(self, built_package, uv_stub):
        done = {"exit": 0, "stdout": ["MULTI_LLM_RESULT: " + json.dumps({
            "state": "done", "exit": 0, "artifacts": [],
            "next": f"uv run -- python multi_llm.py apply-commit-fixes {PINNED}"})]}
        result, _ = uv_stub.run(built_package, _range_call(), [_commit_launch(), done])
        assert result["next"]["args"] == {
            "mode": "apply-commit-fixes", "revs": PINNED, "plan": "", "question": "",
            "extra_flags": []}
        assert PINNED in result["next"]["human"]


class TestTheCommitBlocksAreRelayedOnce:
    """§2.3 "Relay": the launch printed the block before it detached, and a
    tool route renders it into the result from the result line's
    `commit_range` (and `[COMMIT_FIXES]` from `commit_fixes`), as printed, once."""

    def test_the_commit_block_comes_from_the_launch_s_result_line(
        self, built_package, uv_stub
    ):
        record = _range_record()
        result, _ = uv_stub.run(built_package, _range_call(),
                                [_commit_launch(record), _DONE])
        assert result["commit_blocks"] == "\n".join(record["lines"])
        # Right after the way forward and the message, ahead of the rest.
        keys = list(result)
        assert set(keys[:keys.index("commit_blocks")]) <= {
            "ok", "state", "user_next_step", "resume_command", "resume_why",
            "resume_answers", "resume_markdown", "no_command_reason", "next",
            "abort_command", "options", "message"}

    def test_the_fixes_block_comes_from_the_terminal_poll_and_leaves_output(
        self, built_package, uv_stub
    ):
        block = range_mod.FixBlock(to_apply=2, per_commit=[(FULL_HEAD, 2, "Second")],
                                   unattributed=0, skipped_changed=1,
                                   changed_files=["b.py"], head=FULL_HEAD)
        lines = range_mod.render_fix_block(block)
        done = {"exit": 0, "stdout": ["status view", *lines, "MULTI_LLM_RESULT: "
                                      + json.dumps({
                                          "state": "done", "exit": 0, "artifacts": [],
                                          "next": None, REVS_SHAPE["fixes_key"]: {
                                              "to_apply": 2,
                                              REVS_SHAPE["lines_key"]: lines}})]}
        result, _ = uv_stub.run(built_package, _range_call("apply-commit-fixes"),
                                [_commit_launch(mode="apply-commit-fixes"), done])
        assert result["commit_blocks"] == "\n".join(_range_record()["lines"] + lines)
        assert "[COMMIT_FIXES]" not in result["output"]
        assert "status view" in result["output"]
        assert "lines" not in result["result"]["commit_fixes"]

    def test_a_launch_that_stopped_after_its_block_relays_it_once(
        self, built_package, uv_stub
    ):
        record = _range_record()
        stopped = {"exit": 3, "stdout": [
            *record["lines"], "ERROR: a run is live on this brief",
            "MULTI_LLM_RESULT: " + json.dumps({
                "mode": "review-commits", "state": "needs-human", "exit": 3,
                "artifacts": [], "next": None, "error": "a run is live",
                REVS_SHAPE["range_key"]: record})]}
        result, _ = uv_stub.run(built_package, _range_call(), [stopped])
        assert result["commit_blocks"] == "\n".join(record["lines"])
        assert record["lines"][0] not in result["output"]
        assert "ERROR: a run is live on this brief" in result["output"]
        assert "lines" not in result["result"]["commit_range"]

    def test_a_plan_mode_carries_no_block(self, built_package, uv_stub):
        result, _ = uv_stub.run(
            built_package, {"mode": "review-plan", "plan": "p.md", "question": "",
                            "extra_flags": []}, [_PLAIN_LAUNCH, _DONE])
        assert "commit_blocks" not in result


class TestTheWayForwardLeadsTheResult:
    """Racing re-run 3 (2026-10-05, codex 06b): the model read a cut of a large
    result, `resume_command` sat in the dropped middle, and the model told the
    user there was none. Every result here leads with the way forward."""

    LAUNCH = {"exit": 0, "stdout": [
        "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
    BLOCKED = {"exit": 3, "stdout": [
        "progress line " + "x" * 80 for _ in range(60)] + [
        'MULTI_LLM_RESULT: {"mode":"implement","phase":"implement",'
        '"state":"needs-human","exit":3,"artifacts":[],"next":null}']}
    IMPLEMENT = {"mode": "implement", "plan": "plans/x.md", "question": "",
                 "extra_flags": []}

    def test_a_blocked_run_leads_with_the_resume_command(self, built_package, uv_stub):
        result, _ = uv_stub.run(built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED])
        # Fix round 8: the re-invoke options lead too, ahead of `result`,
        # `output` and `stderr`; the `next: null` beside them does not.
        assert list(result)[:6] == [
            "ok", "state", "user_next_step", "resume_command", "options", "message"]

    def test_the_calls_a_result_hands_back_lead_when_set(self, built_package):
        """Fix round 8: a stopped watch's way forward is its `abort_command`,
        and a running one's its `next`; both sat behind the run's details."""
        ordered = node_json(
            """
            emit([
              Object.keys(T.wayForwardFirst({
                state: "needs-human", ok: false, reason: "r", run_id: "R", log: "/l",
                abort_dispatched: false, abort_command: { tool: "t", args: {} },
                anchor: "/a", message: "m", instructions: "long" })),
              Object.keys(T.wayForwardFirst({
                state: "running", ok: true, run_id: "R", log: "/l", polls: 3,
                next: { tool: "t", args: {} }, abort_command: { tool: "t", args: {} },
                options: null, message: "m", instructions: "long" })),
              Object.keys(T.wayForwardFirst({
                state: "needs-human", ok: false, reason: "r", anchor: "/a", message: "m",
                status_command: { tool: "t", args: {} }, user_next_step: null })),
            ])
            """,
            built_package,
        )
        assert ordered[0] == ["ok", "state", "abort_command", "message", "reason", "run_id",
                              "log", "abort_dispatched", "anchor", "instructions"]
        assert ordered[1] == ["ok", "state", "next", "abort_command", "message", "run_id",
                              "log", "polls", "options", "instructions"]
        assert ordered[2] == ["ok", "state", "user_next_step", "status_command", "message",
                              "reason", "anchor"]

    @pytest.mark.parametrize("key", ["next", "abort_command", "status_command"])
    def test_a_handed_back_call_survives_the_smallest_cut(self, built_package, key):
        """The last form of a result too large for the host keeps the way forward."""
        kept = node_json(
            f"""
            const call = {{ tool: surface.tool_name,
              args: {{ mode: "status", plan: "p.md", question: "", extra_flags: [] }} }}
            const bulk = Object.fromEntries(
              Array.from({{ length: 9000 }}, (_, i) => [`k${{i}}`, "xxxxxxxx"]))
            emit(T.boundResult(T.redactCommand(
              {{ ok: false, state: "needs-human", {key}: call, message: "m", bulk }},
              null, surface)))
            """,
            built_package,
        )
        assert "bulk" not in kept and "result_error" in kept
        assert kept[key]["args"] == {
            "mode": "status", "plan": "p.md", "question": "", "extra_flags": []}

    def test_no_command_leads_with_its_reason(self, built_package, uv_stub):
        result, _ = uv_stub.run(built_package, self.IMPLEMENT, [self.LAUNCH, self.BLOCKED],
                                extra_env={"STUB_RESUME_FAIL": "1"})
        assert list(result)[:4] == ["ok", "state", "user_next_step", "no_command_reason"]

    def test_a_finished_phase_leads_with_its_next_step(self, built_package, uv_stub):
        step = {"phase": "generate-tasks", "command": "/multi-llm --generate-tasks x.md",
                "complete": False}
        done = {"exit": 0, "stdout": ["MULTI_LLM_RESULT: " + json.dumps({
            "state": "done", "exit": 0, "artifacts": [], "next": None,
            "user_next_step": step})]}
        result, _ = uv_stub.run(
            built_package, {"mode": "review-plan", "plan": "x.md", "question": "",
                            "extra_flags": []}, [self.LAUNCH, done])
        assert list(result)[:3] == ["ok", "state", "user_next_step"]
        assert result["user_next_step"] == step

    def test_the_instructions_come_last(self, built_package):
        ordered = node_json(
            """
            emit(Object.keys(T.wayForwardFirst({
              instructions: "long", exit: 0, ok: true, next: null, state: "done",
              message: "m", user_next_step: null })))
            """,
            built_package,
        )
        assert ordered == ["ok", "state", "user_next_step", "message", "exit", "next",
                           "instructions"]


class TestAFailedResultSaysWhatTheUserCanRun:
    """Racing re-run 2026-10-04 (opencode #3/#4): a failed generate-tasks came
    back with the same re-invoke option twice, its plan absolute, the
    dispatcher's own retry and resume lines replaced by a removal note, and
    no command key at all — and the host model printed a next command it had
    composed itself. Every failed result now says what the user can run."""

    PLAN = "plans/racing-game.md"
    ARGS = {"mode": "generate-tasks", "plan": PLAN, "question": "", "extra_flags": []}
    LAUNCH = {"exit": 0, "stdout": [
        "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}

    @staticmethod
    def _surface(package):
        return json.loads((package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))

    def _failed(self, tmp_path):
        """The poll a failed detached generate-tasks answers with: its own
        retry hint (`--yes`, from the worker) and status's `resume with:` line
        (the launcher's `--detach`), both naming the plan absolutely."""
        absolute = str(tmp_path / "plans" / "racing-game.md")
        prefix = "uv run --frozen --no-dev --project /skill -- python /skill/multi_llm.py"
        body = {"mode": "generate-tasks", "phase": None, "state": "needs-human",
                "exit": 3, "artifacts": [], "next": None}
        return {"exit": 3, "stdout": [
            "Re-invoke to retry only the failures (task_generation):",
            f"  {prefix} generate-tasks {word(absolute)} --host opencode --yes",
            f"      resume with: {prefix} generate-tasks {word(absolute)} "
            "--host opencode --detach --yes",
            "MULTI_LLM_RESULT: " + json.dumps(body),
        ]}

    def test_one_option_per_call_with_the_plan_as_typed(self, built_package, uv_stub,
                                                        tmp_path):
        result, _ = uv_stub.run(built_package, self.ARGS,
                                [self.LAUNCH, self._failed(tmp_path)],
                                extra_env={"STUB_RESUME_FAIL": "1"})
        calls = [option for option in result["options"] if "tool" in option]
        assert len(calls) == 1, result["options"]
        assert calls[0]["args"] == {"mode": "generate-tasks", "plan": self.PLAN,
                                    "question": "", "extra_flags": []}
        assert str(tmp_path) not in calls[0]["human"]
        assert result["options"][-1] == {
            "human": self._surface(built_package)["needs_human_option"]}

    def test_the_redacted_lines_name_the_hosts_own_command(self, built_package,
                                                           uv_stub, tmp_path):
        result, _ = uv_stub.run(built_package, self.ARGS,
                                [self.LAUNCH, self._failed(tmp_path)],
                                extra_env={"STUB_RESUME_FAIL": "1"})
        spelled = f"/multi-llm --generate-tasks {self.PLAN}"
        lines = result["output"].split("\n")
        assert f"  {spelled}" in lines
        assert f"      resume with: {spelled}" in lines
        blob = json.dumps({key: result.get(key)
                           for key in ("output", "result", "options", "stderr", "message")})
        assert "uv run" not in blob and "multi_llm.py" not in blob
        assert "a runnable command was removed" not in blob

    def test_no_resume_means_an_explicit_no_command(self, built_package, uv_stub,
                                                    tmp_path):
        surface = self._surface(built_package)
        result, _ = uv_stub.run(built_package, self.ARGS,
                                [self.LAUNCH, self._failed(tmp_path)],
                                extra_env={"STUB_RESUME_FAIL": "1"})
        assert "user_next_step" in result and result["user_next_step"] is None
        assert result["no_command_reason"] == surface["no_command_reason"]
        assert "resume_command" not in result
        assert result["message"].endswith(surface["needs_human_message"]["no_command"])

    def test_a_resume_command_replaces_the_no_command(self, built_package, uv_stub,
                                                      tmp_path):
        surface = self._surface(built_package)
        result, _ = uv_stub.run(
            built_package, self.ARGS, [self.LAUNCH, self._failed(tmp_path)],
            extra_env={"STUB_RESUME_COMMAND": f"/multi-llm --generate-tasks {self.PLAN}"})
        assert result["resume_command"] == f"/multi-llm --generate-tasks {self.PLAN}"
        assert result["user_next_step"] is None
        assert "no_command_reason" not in result
        assert result["message"].endswith(surface["needs_human_message"]["resume"])

    def test_the_resume_option_is_the_resume_command(self, built_package, uv_stub,
                                                     tmp_path):
        """OpenCode racing run 4 (02): a stopped `--agent-decide` apply run
        came back with the resume offered as `--agent-decide --resume` while
        `resume_command` read `--resume`. This tool composes `--yes`, which
        already means `--agent-decide` in an apply phase, so the replay drops
        it and the two agree. Both strings are built by the real Python:
        `status`'s `resume with:` line from the launch's replay flags,
        `resume_command` by `next_phase`."""
        from utils import next_phase

        absolute = str(tmp_path / "plans" / "racing-game.md")
        recorded = cli_common.replay_flags("apply-suggestions", [
            "--plan-file", absolute, "--agent-decide", "--host", "opencode",
            "--yes", "--exec-subagents", "--detach"])
        view = {"run": {"mode": "apply-suggestions", "replay_flags": recorded},
                "progress": {}}
        resume_with = run_status._resume_command(view, Path(absolute))
        command = next_phase.resume_command(
            self.PLAN, "opencode", "package", "apply-suggestions",
            workflow={"phases": {"apply-suggestions": {"status": "in_progress"}}})
        body = {"mode": "apply-suggestions", "phase": "apply-suggestions",
                "state": "needs-human", "exit": 3, "artifacts": [], "next": None}
        stopped = {"exit": 3, "stdout": [
            f"      resume with: {resume_with}",
            "MULTI_LLM_RESULT: " + json.dumps(body)]}
        args = {"mode": "apply-suggestions", "plan": self.PLAN, "question": "",
                "extra_flags": ["--yes", "--agent-decide"]}

        result, _ = uv_stub.run(built_package, args, [self.LAUNCH, stopped],
                                extra_env={"STUB_RESUME_COMMAND": command})

        assert result["resume_command"] == command
        calls = [option for option in result["options"] if "tool" in option]
        assert [call["args"] for call in calls] == [{
            "mode": "apply-suggestions", "plan": self.PLAN, "question": "",
            "extra_flags": command.split()[3:]}]
        assert command.split()[3:] == ["--resume"]

    def test_an_error_result_says_so_too(self, built_package, uv_stub):
        surface = self._surface(built_package)
        crashed = {"exit": 1, "stdout": [
            'MULTI_LLM_RESULT: {"state":"error","exit":1,"artifacts":[],"next":null}']}
        result, _ = uv_stub.run(built_package, self.ARGS, [self.LAUNCH, crashed])
        assert result["ok"] is False
        assert result["user_next_step"] is None
        assert result["no_command_reason"] == surface["no_command_reason"]
        assert not result["message"].endswith(surface["needs_human_message"]["no_command"])

    def test_a_finished_run_and_a_refused_call_carry_neither(self, built_package,
                                                             uv_stub):
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}
        result, _ = uv_stub.run(built_package, self.ARGS, [self.LAUNCH, done])
        assert "no_command_reason" not in result and "user_next_step" not in result
        refused, calls = uv_stub.run(
            built_package, dict(self.ARGS, extra_flags=["--detach"]), [done])
        assert calls == [] and refused["ok"] is False
        assert "no_command_reason" not in refused and "user_next_step" not in refused

    def test_an_older_surface_keeps_the_note_and_drops_only_the_sentences(
        self, built_package, tmp_path
    ):
        """Additive within schema v5: without `user_command` a redacted command
        keeps its pointer, and without `no_command_reason` the null stands alone."""
        absolute = str(tmp_path / "p.md")
        out = node_json(
            f"""
            const bare = structuredClone(surface)
            delete bare.dispatcher.user_command
            delete bare.no_command_reason
            delete bare.needs_human_message.no_command
            const values = {{ word: "generate-tasks", plan: {json.dumps(absolute)},
                             planArg: "p.md", question: "", extraFlags: [] }}
            const child = {{
              code: 3, argv: ["uv"], stderr: "", resultRaw: null, truncated: false,
              banner: {{}}, aborted: false, timedOut: false, spawnError: null,
              result: {{ state: "needs-human", exit: 3, next: null }},
              stdout: "  uv run -- python /s/multi_llm.py generate-tasks " +
                {json.dumps(absolute)} + " --yes\\n",
            }}
            const terminal = T.terminalResult(child, {{ anchor: "/a", surface: bare, values }})
            emit({{ terminal, finished: T.finishOutcome({{ ...terminal }}, {{}}, bare) }})
            """,
            built_package,
        )
        assert "a runnable command was removed" in out["terminal"]["output"]
        finished = out["finished"]
        assert finished["user_next_step"] is None
        assert "no_command_reason" not in finished
        assert finished["message"] == out["terminal"]["message"]


UV_PREFIX = "uv run --frozen --no-dev --project /skill -- python /skill/multi_llm.py"


class TestAReportCallOnAFailedRun:
    """Adversarial review 2026-10-05: a direct `status` (or `abort`) call on a
    failed write run re-spelled status's `resume with:` line into the host's
    command, then asked `--blocked status` — which answers nothing, status is
    no phase — and so added `user_next_step: null`, `no_command_reason` and
    "give the user no command to type" beside output that visibly named one."""

    PLAN = "plans/x.md"
    STATUS = {"mode": "status", "plan": PLAN, "question": "", "extra_flags": []}
    SPELLED = "/multi-llm --implement plans/x.md --resume"

    def _failed(self, tmp_path, **body):
        """A status poll of a failed implement run (exit 3), plan absolute."""
        absolute = str(tmp_path / "plans" / "x.md")
        payload = {"mode": "implement", "phase": "implement",
                   "state": "needs-human", "exit": 3, "artifacts": [], "next": None}
        payload.update(body)
        return {"exit": 3, "stdout": [
            "implement: failed (batch 2 of 4)",
            f"      resume with: {UV_PREFIX} implement {word(absolute)} --host opencode "
            "--detach --resume",
            "MULTI_LLM_RESULT: " + json.dumps(payload),
        ]}

    def _asked(self, uv_stub):
        path = Path(str(uv_stub.log_path) + ".resume")
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        return [argv[argv.index("--blocked") + 1]
                for argv in (json.loads(line) for line in lines if line)]

    def test_it_asks_about_the_runs_own_phase(self, built_package, uv_stub, tmp_path):
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        result, _ = uv_stub.run(built_package, self.STATUS, [self._failed(tmp_path)],
                                extra_env={"STUB_RESUME_ONLY": "implement"})
        assert self._asked(uv_stub) == ["implement"]
        assert result["resume_command"] == self.SPELLED
        assert f"resume with: {self.SPELLED}" in result["output"]
        assert "no_command_reason" not in result
        assert result["message"].endswith(surface["needs_human_message"]["resume"])

    def test_an_unpinned_listing_names_it_through_its_one_option(
        self, built_package, uv_stub, tmp_path
    ):
        """A bare `status` keeps `mode: status, phase: null` on its result line;
        the one phase its output re-invokes is the run's."""
        result, _ = uv_stub.run(
            built_package, self.STATUS,
            [self._failed(tmp_path, mode="status", phase=None)],
            extra_env={"STUB_RESUME_ONLY": "implement"})
        assert self._asked(uv_stub) == ["implement"]
        assert result["resume_command"] == self.SPELLED

    def test_no_lookup_answer_beside_a_visible_one_claims_no_absence(
        self, built_package, uv_stub, tmp_path
    ):
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        result, _ = uv_stub.run(built_package, self.STATUS, [self._failed(tmp_path)],
                                extra_env={"STUB_RESUME_ONLY": "review-plan"})
        assert f"resume with: {self.SPELLED}" in result["output"]
        assert "resume_command" not in result
        assert result["user_next_step"] is None
        assert "no_command_reason" not in result
        assert not result["message"].endswith(
            surface["needs_human_message"]["no_command"])

    def test_a_phase_call_still_says_there_is_none(self, built_package, uv_stub,
                                                   tmp_path):
        """On a phase's own exit 3 the lookup is authoritative: a visible retry
        it does not back is one that would repeat the stop."""
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        launch = {"exit": 0, "stdout": [
            "run_id: R", "log: /l",
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        result, _ = uv_stub.run(
            built_package, dict(self.STATUS, mode="implement"),
            [launch, self._failed(tmp_path)],
            extra_env={"STUB_RESUME_ONLY": "review-plan"})
        assert self._asked(uv_stub) == ["implement"]
        assert result["no_command_reason"] == surface["no_command_reason"]


class TestARunStillAliveIsNoFinishedStop:
    """Adversarial review 2026-10-05: `abortAndReport` / `orphanReport` are
    `ok: false` with no `exit` — the run outlived the call (or its abort is
    unconfirmed) — and still got "this phase did not finish … nothing names a
    re-run" as their `no_command_reason`."""

    def test_the_continuation_cap_stop_carries_no_reason(self, built_package, uv_stub):
        payload = ('MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
                   '"artifacts":["a"],"next":"uv run -- python multi_llm.py '
                   'review-plan p.md --reaggregate"}')
        launch = lambda rid: {"exit": 0, "stdout": [  # noqa: E731
            f"run_id: {rid}", "log: /tmp/l.log", payload]}
        aborted = {"exit": 0, "stdout": [
            "aborted", 'MULTI_LLM_RESULT: {"mode":"status","state":"done","exit":0,'
            '"artifacts":[],"next":null}']}
        result, _ = uv_stub.run(
            built_package,
            {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []},
            [launch("RID-1"), {"exit": 0, "stdout": [payload]},
             launch("RID-2"), {"exit": 0, "stdout": [payload]}, aborted],
            extra_env={"MLLM_TEST_NEXT_CAP": "1"})
        assert result["ok"] is False and result["run_id"] == "RID-2"
        assert result.get("exit") is None
        assert "no_command_reason" not in result

    def test_an_abandoned_watch_carries_no_reason(self, built_package, uv_stub):
        live = {"exit": 2, "stdout": [
            "log: /tmp/r.log",
            'MULTI_LLM_RESULT: {"state":"running","exit":2,"artifacts":[],'
            '"next":"uv run -- python /s/multi_llm.py status p.md --view run '
            '--wait --run-id RID-77"}']}
        done = {"exit": 0, "stdout": [
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}
        result, _ = uv_stub.run(
            built_package,
            {"mode": "status", "plan": "p.md", "question": "",
             "extra_flags": ["--view", "run", "--wait", "--run-id", "RID"]},
            [live, done], extra_env={"MLLM_TEST_POLL_BUDGET_MS": "1"})
        assert result["ok"] is False and result["run_id"] == "RID-77"
        assert "no_command_reason" not in result

    def test_a_refusal_before_any_run_keeps_it(self, built_package):
        out = node_json(
            """
            const alive = T.finishOutcome(
              { state: "needs-human", ok: false, run_id: "R", message: "m" }, {}, surface)
            const refused = T.finishOutcome(
              { state: "needs-human", ok: false, message: "m" }, {}, surface)
            emit({ alive, refused })
            """,
            built_package,
        )
        assert "no_command_reason" not in out["alive"]
        assert out["alive"]["user_next_step"] is None
        assert out["refused"]["no_command_reason"]


class TestARedactedCommandCutAtAQuote:
    """Adversarial review 2026-10-05: the runnable pattern stops at a `"`, and
    `shlex.quote` spells an apostrophe `'"'"'`, so an `ask` retry whose question
    held one was matched up to the first `"`, parsed as question `what`, and
    re-spelled — and offered as an option — mangled."""

    PLAN = "plans/racing game.md"

    def _probe(self, package, tmp_path, question):
        absolute = str(tmp_path / "plans" / "racing game.md")
        command = cli_common.retry_command("ask", absolute, question, "--reaggregate",
                                           flags=[])
        return node_json(
            f"""
            const values = {{ word: "ask", plan: {json.dumps(absolute)},
                             planArg: {json.dumps(self.PLAN)}, question: "",
                             extraFlags: [] }}
            const child = {{ result: null, stderr: "",
                            stdout: "ask: " + {json.dumps(command)} + "\\n" }}
            emit({{
              output: T.redactCommand(child.stdout, null, surface,
                                      T.respellerFor(surface, values)),
              calls: T.toolCallsFor(child, surface, values),
            }})
            """,
            package,
        )

    def test_an_apostrophe_is_re_spelled_whole(self, built_package, tmp_path):
        out = self._probe(built_package, tmp_path, "what's next")
        assert out["output"].strip() == \
            f'ask: /multi-llm --ask "{self.PLAN}" "what\'s next" --reaggregate'
        (call,) = out["calls"]
        assert call["args"]["question"] == "what's next"

    def test_a_double_quote_keeps_the_pointer(self, built_package, tmp_path):
        out = self._probe(built_package, tmp_path, 'what\'s "up"')
        assert "a runnable command was removed" in out["output"]
        assert "/multi-llm --ask" not in out["output"]
        assert "uv run" not in out["output"]
        assert all(call.get("args", {}).get("question") != "what"
                   for call in out["calls"])
        assert [call.get("unparseable") for call in out["calls"]] == [True]

    def test_a_cut_after_a_closing_quote_is_refused(self, built_package):
        """The guard itself: a match that a `"` cut right after a closing
        quote may have lost the rest of its last token."""
        out = node_json(
            """
            const values = { word: "ask", plan: "/w/p.md", planArg: "p.md",
                             question: "", extraFlags: [] }
            const text = "uv run -- python /s/multi_llm.py ask /w/p.md 'a'\\"x\\"\\n"
            emit({
              output: T.redactCommand(text, null, surface, T.respellerFor(surface, values)),
              calls: T.toolCallsFor({ result: null, stderr: "", stdout: text },
                                    surface, values),
            })
            """,
            built_package,
        )
        assert out["output"].startswith("<a runnable command was removed")
        assert [call.get("unparseable") for call in out["calls"]] == [True]


class TestASymlinkedAnchor:
    """Adversarial review 2026-10-05: the call's plan is resolved without
    following symlinks, the dispatcher prints `Path(…).resolve()`, so under a
    symlinked workspace the two never compared equal and every re-spelled
    command and option carried the absolute real path instead of the plan as
    typed."""

    def test_the_real_path_is_put_back_as_typed(self, built_package, uv_stub, tmp_path):
        real = tmp_path / "real"
        (real / "plans").mkdir(parents=True)
        (real / "plans" / "x.md").write_text("# x\n", encoding="utf-8")
        link = tmp_path / "link"
        link.symlink_to(real, target_is_directory=True)
        resolved = str((link / "plans" / "x.md").resolve())
        assert resolved.startswith(str(real.resolve()))
        launch = {"exit": 0, "stdout": [
            "run_id: R", "log: /l",
            'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
        failed = {"exit": 3, "stdout": [
            f"  {UV_PREFIX} generate-tasks {word(resolved)} --host opencode --yes",
            'MULTI_LLM_RESULT: {"state":"needs-human","exit":3,"next":null}']}
        result, _ = uv_stub.run(
            built_package,
            {"mode": "generate-tasks", "plan": "plans/x.md", "question": "",
             "extra_flags": []},
            [launch, failed], ctx={"directory": str(link)},
            extra_env={"STUB_RESUME_FAIL": "1"})
        assert "  /multi-llm --generate-tasks plans/x.md" in result["output"].split("\n")
        calls = [option for option in result["options"] if "args" in option]
        assert [call["args"]["plan"] for call in calls] == ["plans/x.md"]
        assert str(real.resolve()) not in json.dumps(result)

    def test_on_windows_the_real_path_is_the_native_one(self, built_package, tmp_path):
        """Windows port, round seven: there the dispatcher's ``Path.resolve()``
        and its root's ``os.path.realpath`` answer the on-disk case (and the
        long name for an 8.3 one), which the JS ``fs.realpathSync`` walk never
        does, so an anchor spelled in another case named the plan absolutely
        in every command handed back. Forced to ``win32``, with the native call
        folding case as ``GetFinalPathNameByHandleW`` does there; on any other
        platform the walk is still the answer, case and all."""
        root = tmp_path / "Proj"
        (root / "plans").mkdir(parents=True)
        real = str(root / "plans" / "x.md")
        Path(real).write_text("# x\n", encoding="utf-8")
        shouted = str(tmp_path / "PROJ" / "plans" / "x.md")
        answers = node_json(
            f"""
            const fs = (await import("node:fs")).default
            const real = {json.dumps(real)}, root = {json.dumps(str(root))}
            const known = [real, root]
            fs.realpathSync.native = (target) => {{
              const hit = known.find((p) => p.toLowerCase() === target.toLowerCase())
              if (hit) return hit
              throw Object.assign(new Error("ENOENT"), {{ code: "ENOENT" }})
            }}
            const values = {{ plan: {json.dumps(shouted)}, planArg: "plans/x.md" }}
            Object.defineProperty(process, "platform", {{ value: "linux" }})
            const elsewhere = T.typedPlan(real, values)
            Object.defineProperty(process, "platform", {{ value: "win32" }})
            const rooted = {{ planArg: "plans/x.md" }}
            T.planFromRoot({{ ran_from_root: root }}, rooted,
                           {json.dumps(str(tmp_path / "PROJ"))},
                           {{ dispatcher: {{ ran_from_root_key: "ran_from_root" }} }})
            emit({{ elsewhere, windows: T.typedPlan(real, values), rooted: rooted.plan }})
            """,
            built_package,
        )
        assert answers == {"elsewhere": real, "windows": "plans/x.md", "rooted": real}


#: Values the plan quoting must agree on with `next_phase.quote_plan_arg`.
QUOTE_CASES = [
    "plans/x.md", "plans/my plan.md", "plans/it's.md", 'plans/a"b.md',
    "plans/a\"b'c.md", "C:\\skill\\x.md", "tab\there", "--quick", "a,b", "",
]


class TestRestatedComposedFlags:
    """Racing re-run 2026-10-04 (opencode #1): big-pickle put `--yes` in
    extra_flags on four calls and each came back "reserved". A flag this tool
    composes with the same meaning is now dropped, quietly since run 6
    (#10a/#14: the note was relayed as "`--yes` was dropped from your flags");
    one whose meaning would differ is still refused."""

    ARGS = {"mode": "review-plan", "plan": "p.md", "question": "", "extra_flags": []}
    DONE = {"exit": 0, "stdout": [
        "run_id: R", "log: /l", 'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}']}
    FINISHED = {"exit": 0, "stdout": [
        'MULTI_LLM_RESULT: {"state":"done","exit":0,"artifacts":[],"next":null}']}

    @pytest.mark.parametrize("flags, shown", [
        (["--yes"], "--yes"), (["-y"], "-y"), (["--non-interactive"], "--non-interactive"),
        (["--exec-subagents"], "--exec-subagents"), (["--ye"], "--ye"),
        (["--host", "opencode"], "--host opencode"), (["--host=opencode"], "--host=opencode"),
    ])
    def test_a_restated_flag_runs_quietly(self, built_package, uv_stub, flags, shown):
        result, calls = uv_stub.run(
            built_package, dict(self.ARGS, extra_flags=[*flags, "--quick"]),
            [self.DONE, self.FINISHED])
        surface = json.loads((built_package / "dist" / "cli-surface.json").read_text(encoding="utf-8"))
        assert result["ok"] is True, result
        launch = _dispatcher_argv(calls[0])
        for baked in surface["baked_flags"]:
            if baked.startswith("-"):
                assert launch.count(baked) == 1, launch
        assert "--quick" in launch
        assert not set(flags) - set(surface["baked_flags"]) & set(launch)
        assert "extra_flags_note" not in result
        assert "note" not in surface["reserved_flags"]["redundant"]
        assert "leave them out" not in json.dumps(result)

    @pytest.mark.parametrize("flags", [
        ["--host", "codex"], ["--host=codex"], ["--host"], ["--detach"],
        ["--interactive"], ["--internal-worker"], ["--if-not-running"], ["--yes=1"],
    ])
    def test_a_flag_with_another_meaning_is_still_refused(self, built_package,
                                                          uv_stub, flags):
        result, calls = uv_stub.run(
            built_package, dict(self.ARGS, extra_flags=flags), [self.DONE])
        assert result["ok"] is False and calls == []
        assert "extra_flags_note" not in result

    def test_a_surface_without_the_set_refuses_as_before(self, built_package):
        out = node_json(
            """
            const bare = structuredClone(surface)
            delete bare.reserved_flags.redundant
            emit(T.validateArgs(
              {mode: "review-plan", plan: "p.md", question: "", extra_flags: ["--yes"]},
              bare,
            ))
            """,
            built_package,
        )
        assert out["ok"] is False and "reserved" in out["error"]

    def test_the_quoting_agrees_with_the_dispatchers(self, built_package):
        from utils import next_phase

        quoted = node_json(
            f"emit({json.dumps(QUOTE_CASES)}.map((v) => T.quoteForReader(v)))",
            built_package,
        )
        assert quoted == [next_phase.quote_plan_arg(v) for v in QUOTE_CASES]


# ===========================================================================
# Staging, the sweep and the version chain
# ===========================================================================

class TestStaging:
    def test_payload_allowlist_matches_the_build_context(self):
        """The allowlist is *parsed*, never typed — and the parse is guarded.

        It already exists in this repository twice, where an existing test
        asserts the two equal in both directions. A third hand-typed copy inside
        a build script would be exactly the single-source failure this project
        forbids, so the build parses the manifest and this row proves the parse
        agrees with the manifest's own reader.
        """
        from tests import test_build_context

        parsed = payload.runtime_allowlist(REPO_ROOT)
        assert parsed, "the product-under-test block parsed empty"
        manifest_patterns = [
            row.pattern for row in test_build_context._load_manifest(
                SKILL_ROOT / "tests" / "container" / "context_manifest.txt"
            )
        ]
        for pattern in parsed:
            assert pattern in manifest_patterns, (
                f"{pattern!r} is not a manifest pattern — the parse has drifted"
            )
        # It stops at the rig block: tracked-but-not-runtime is left behind.
        assert not any("tests/" in pattern for pattern in parsed)

    def test_the_glob_rule_matches_the_manifest_reader(self):
        """``*`` stops at a separator, in both readers.

        ``fnmatch`` translates ``*`` to ``.*``, which would make
        ``skills/multi-llm/*.py`` match every ``.py`` in every subtree — and the
        payload would silently ship this repository's own test corpus. That is
        not hypothetical; it is what this rule was written in response to.
        """
        assert payload._matches("skills/multi-llm/modes.py", "skills/multi-llm/*.py")
        assert not payload._matches(
            "skills/multi-llm/tests/test_x.py", "skills/multi-llm/*.py"
        )
        assert payload._matches(
            "skills/multi-llm/utils/a/b.py", "skills/multi-llm/utils/**"
        )

    def test_the_staged_set_equals_the_allowlist_expansion(self, tmp_path):
        """Nothing unexpected, and nothing missing.

        Staged **fresh**, never into the session-scoped build: the rows that
        drive the real dispatcher run ``uv run --project`` against that tree,
        which creates a ``.venv`` and ``__pycache__`` inside the staged payload.
        That is a true fact about this route rather than a staging bug — every
        installed version pays for its own venv, inside the installed package —
        so the assertion grades what staging produced, not what later use added.
        """
        destination = tmp_path / "payload"
        payload.stage(REPO_ROOT, destination, allow_dirty=True)
        staged = {
            str(path.relative_to(destination)).replace(os.sep, "/")
            for path in destination.rglob("*")
            if path.is_file()
        }
        expected = {
            path[len("skills/multi-llm/"):]
            for path in payload.selected_files(REPO_ROOT, "skills/multi-llm")
        }
        assert staged == expected

        # The regressions the old denylist caught, kept as regressions.
        for forbidden in ("tests/", ".venv/", "__pycache__/",
                          ".pytest_cache/", "plans/"):
            assert not any(path.startswith(forbidden) for path in staged), (
                f"{forbidden} reached the payload"
            )

    def test_the_required_inventory_is_complete(self, built_package):  # noqa: D401
        """Every resource the runtime reads is present.

        This is the assertion that catches a **short** payload, which no absence
        list can see. A missing message or template file is an ``ENOENT`` raised
        from inside a dispatch, which on this route is a silent exit 0 — and at
        least one entry is fatal rather than cosmetic: the provider registry
        loads ``providers.yaml`` by a path relative to its own file.
        """
        root = built_package / "skills" / "multi-llm"
        for relative in payload.REQUIRED_INVENTORY:
            assert (root / relative).is_file(), f"missing {relative}"
        for tree in payload.REQUIRED_TREES:
            assert any((root / tree).rglob("*")), f"{tree} is empty"

    def test_every_mode_table_target_module_is_staged(self, built_package):
        """Every ``modes.py`` ``target_module`` is present in the staged payload.

        The regression this guards: ``modes.py`` can name a ``target_module``
        the static :data:`payload.REQUIRED_INVENTORY` never anticipated, and
        ``payload.stage``'s allowlist takes its candidate file list from ``git
        ls-files`` alone — an untracked implementation file is invisible to
        both, so a build can succeed while shipping a dispatch table that
        points nowhere. ``utils/doctor.py`` shipped exactly that gap once:
        ``modes.py`` already routed ``doctor`` to ``utils.doctor`` while
        ``utils/doctor.py`` itself was untracked. ``pkg_build.target_module_paths``
        derives the same set the dispatcher resolves lazily at runtime, and
        ``build()`` now feeds it to ``payload.stage`` as ``required_extra`` — this
        asserts the set it derives is actually satisfied by what shipped.
        """
        root = built_package / "skills" / "multi-llm"
        derived = pkg_build.target_module_paths()
        assert derived, "modes.py declared no target_module at all"
        for relative in derived:
            assert (root / relative).is_file(), (
                f"modes.py dispatches to {relative}, but it is missing from "
                "the staged payload"
            )

    def test_required_extra_catches_an_untracked_target_module(self, tmp_path):
        """``required_extra`` closes exactly the gap ``doctor.py`` fell through.

        A target module that exists on disk but was never ``git add``ed is
        invisible to ``git ls-files``, so it never becomes a staging candidate
        — the exact shape of the real regression, reproduced independently of
        the real ``modes.py`` with a minimal synthetic repo staged under
        ``--allow-dirty`` (the posture ``MULTI_LLM_ALLOW_DIRTY=1`` builds run
        under, which is what let the real gap ship). ``required`` and
        ``required_trees`` are passed empty so the raise can only be coming
        from ``required_extra`` itself, isolating the new parameter from the
        static defaults it is additive to.
        """
        repo = tmp_path / "repo"
        (repo / "skills" / "multi-llm" / "utils").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "skills" / "multi-llm" / "modes.py").write_text(
            "x = 1\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "c"], check=True,
        )
        # On disk, never `git add`ed — the doctor.py shape.
        (repo / "skills" / "multi-llm" / "utils" / "doctor.py").write_text(
            "x = 1\n", encoding="utf-8"
        )

        with pytest.raises(payload.PayloadError, match="utils/doctor.py"):
            payload.stage(
                repo,
                tmp_path / "payload",
                allow_dirty=True,
                allowlist=("skills/multi-llm/**",),
                required=(),
                required_trees=(),
                required_extra=("utils/doctor.py",),
            )

    def test_the_staging_sweep_refuses_a_planted_secret(self, tmp_path):
        """A sweep nobody proved catches anything is not a sweep."""
        tree = tmp_path / "tree"
        (tree / "sub").mkdir(parents=True)
        (tree / "sub" / "ok.py").write_text("x = 1\n", encoding="utf-8")
        payload.scan_tree(tree)  # clean

        planted = [
            ("notes.md", "the key is sk-" + "a" * 40),
            ("config.yaml", "token: ghp_" + "b" * 36),
            ("aws.txt", "AKIA" + "C" * 16),
        ]
        for name, body in planted:
            target = tree / "sub" / name
            target.write_text(body, encoding="utf-8")
            with pytest.raises(payload.PayloadError, match="credential-shaped"):
                payload.scan_tree(tree)
            target.unlink()

        # By filename and by location, not only by content.
        for name in (".env", "id_rsa", "creds/auth.json"):
            target = tree / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("x", encoding="utf-8")
            with pytest.raises(payload.PayloadError):
                payload.scan_tree(tree)
            target.unlink()

    def test_staging_refuses_a_dirty_tree(self, tmp_path):
        """A build that ships local state is one nobody can reproduce.

        On npm the result is immutable the moment it is published, so the refusal
        is a default rather than a warning. ``--allow-dirty`` stages to scratch
        for a local test and never reaches a publish.
        """
        repo = tmp_path / "repo"
        (repo / "skills" / "multi-llm").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / "skills" / "multi-llm" / "a.py").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "c"], check=True
        )
        (repo / "skills" / "multi-llm" / "a.py").write_text("y", encoding="utf-8")
        with pytest.raises(payload.PayloadError, match="dirty tree"):
            payload.assert_clean(repo, "skills/multi-llm")

    def test_version_source_is_singular(self):
        """One file owns the number; every other appearance agrees with it.

        The chain is rooted at ``skills/multi-llm/pyproject.toml`` rather than at
        the npm manifest, and one fact settles it: **``pyproject.toml`` is inside
        the npm tarball.** It is on the allowlist and in the required inventory,
        so a package published as ``1.0.0`` would ship a payload internally
        declaring something else — and this row would then have to be written to
        *tolerate* that drift, which is the exact opposite of what it is for.
        """
        import tomllib

        pyproject = tomllib.loads(
            (SKILL_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        owner = pyproject["project"]["version"]

        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        assert manifest["version"] == owner, (
            f"package.json says {manifest['version']}, pyproject.toml says {owner}"
        )

        # uv.lock shadows the number and rides along in the same tarball.
        lock = (SKILL_ROOT / "uv.lock").read_text(encoding="utf-8")
        assert re.search(
            rf'name = "multi-llm"\nversion = "{re.escape(owner)}"', lock
        ), f"uv.lock does not declare {owner}"

        # The capability data's copy, which the generated docs render the pinned
        # spec from — so a hand-edited version there is a CI failure.
        from utils import host_capabilities as caps

        block = caps.entry("opencode").get("package")
        assert block is not None, (
            "opencode's capability entry has no `package` block; the pinned "
            "spec the generated docs render comes from it, so its absence is a "
            "break in the chain rather than a reason to skip the check"
        )
        assert block["version"] == owner, (
            f"capabilities.yaml says {block['version']}, pyproject.toml says {owner}"
        )
        assert block["name"] == manifest["name"], (
            f"capabilities.yaml says {block['name']}, package.json says "
            f"{manifest['name']}"
        )

        plugin_manifest = REPO_ROOT / ".claude-plugin" / "plugin.json"
        assert plugin_manifest.is_file(), (
            f"{plugin_manifest} is missing; it is the Claude Code end of the "
            "same chain"
        )
        declared = json.loads(plugin_manifest.read_text(encoding="utf-8"))
        assert "version" in declared, (
            ".claude-plugin/plugin.json declares no `version`; an unversioned "
            "manifest silently drops out of the chain instead of failing it"
        )
        assert declared["version"] == owner, (
            f"plugin.json says {declared['version']}, pyproject.toml says {owner}"
        )

        # The generated ends of the chain. Each build fills them from an authored
        # source and they are checked in, so a bump without the regeneration leaves
        # the committed copy behind. On the Claude side that is the file an install
        # actually reads: a root manifest bump alone reaches nobody.
        for tree in DISTRIBUTIONS:
            problem = _generated_version_problem(tree, REPO_ROOT, owner)
            assert problem is None, problem

    @pytest.mark.parametrize("tree", DISTRIBUTIONS, ids=lambda tree: tree.root)
    @pytest.mark.parametrize("state, says", [
        (None, "is missing"),
        ('{"name": "multi-llm"}', "says None"),
        ('{"version": "0.0.1"}', "says 0.0.1"),
        ("{not json", "does not parse"),
    ])
    def test_a_generated_manifest_off_the_chain_names_its_regen(
        self, tmp_path, tree, state, says,
    ):
        """Missing and stale both fail, and both say what to run."""
        manifest = tmp_path / tree.root / tree.version_manifest
        if state is not None:
            manifest.parent.mkdir(parents=True)
            manifest.write_text(state, encoding="utf-8")
        problem = _generated_version_problem(tree, tmp_path, "1.2.3")
        assert problem is not None
        assert says in problem, problem
        assert f"`{tree.regen}`" in problem, problem

    @pytest.mark.parametrize("tree", DISTRIBUTIONS, ids=lambda tree: tree.root)
    def test_a_generated_manifest_on_the_chain_has_no_problem(self, tmp_path, tree):
        manifest = tmp_path / tree.root / tree.version_manifest
        manifest.parent.mkdir(parents=True)
        manifest.write_text('{"version": "1.2.3"}', encoding="utf-8")
        assert _generated_version_problem(tree, tmp_path, "1.2.3") is None

    def test_the_chain_covers_the_claude_install_manifest(self):
        """Named in full, since this is the one path an installed plugin reads its
        version from. Deriving it alone would let a change to the shared list drop
        it from the chain without anything turning red."""
        assert any(
            f"{tree.root}{tree.version_manifest}"
            == "packaging/claude/multi-llm/.claude-plugin/plugin.json"
            and tree.regen == "make claude-regen"
            for tree in DISTRIBUTIONS
        )

    def test_lockfile_parity_with_image(self):
        """The packaged pair matches what the image bakes.

        Read it as "matches what the image bakes", never "matches what a running
        image contains": the image's pre-baked pair is a ``COPY`` of these same
        two repo files, so parity is two path assertions on the Dockerfile plus
        the files themselves. No daemon, no image build.
        """
        dockerfile = (
            SKILL_ROOT / "tests" / "container" / "Dockerfile"
        ).read_text(encoding="utf-8")
        for name in ("pyproject.toml", "uv.lock"):
            assert (SKILL_ROOT / name).is_file()
            assert re.search(
                rf"^COPY\s+.*skills/multi-llm/{re.escape(name)}\s",
                dockerfile,
                re.M,
            ), (
                f"the Dockerfile no longer COPYs skills/multi-llm/{name}; the "
                "packaged pair and the image's would drift silently"
            )
        # And the staged copy is those same files, by construction.
        selected = payload.selected_files(REPO_ROOT, "skills/multi-llm")
        for name in ("pyproject.toml", "uv.lock"):
            assert f"skills/multi-llm/{name}" in selected


# ===========================================================================
# (pack, Linux) — needs npm
# ===========================================================================

def _need_npm():
    if not shutil.which("npm"):
        _unavailable("npm is not on PATH; this row needs `npm pack`")
    if sys.platform.startswith("win"):
        _unavailable("the package job is Linux-only by decision")


@pytest.mark.package
class TestPack:
    def test_package_files_manifest(self, built_package):
        """``npm pack --dry-run`` ships the payload and none of the rig.

        ``files`` semantics are surprising in both directions: with no key at all
        the package-root ignore file becomes the list; with ``files: ["dist"]``
        the skill tree vanishes silently; and with ``files`` naming ``skills`` the
        tree ships whole, ``__pycache__`` included, because ``files`` overrides
        the package-root ignore file.
        """
        _need_npm()
        listing = _pack_listing(built_package)
        for required in (
            "skills/multi-llm/multi_llm.py",
            "skills/multi-llm/pyproject.toml",
            "skills/multi-llm/uv.lock",
            "dist/index.mjs",
            "dist/command.md",
            "dist/cli-surface.json",
        ):
            assert any(name.endswith(required) for name in listing), (
                f"{required} is not in the tarball"
            )
        assert any("skills/multi-llm/instructions/" in n for n in listing)
        for forbidden in ("/tests/", "/.venv/", "__pycache__",
                          ".pytest_cache"):
            assert not any(forbidden in name for name in listing), (
                f"{forbidden} reached the tarball"
            )

    def test_package_ships_license_and_readme(self, built_package):
        """Both are **real files**, not symlinks.

        A symlink inside an npm tarball is a portability hazard.
        """
        _need_npm()
        listing = _pack_listing(built_package)
        assert any(name.endswith("LICENSE") for name in listing)
        assert any(name.endswith("README.md") for name in listing)
        assert not (built_package / "LICENSE").is_symlink()
        assert not (built_package / "README.md").is_symlink()

    def test_package_payload_runs(self, built_package, tmp_path):
        """A **fresh** staged environment imports a real runtime dependency.

        Not ``--help``, which passes even against an empty venv. It runs under
        the *composed* flag list from the single owner, not a hand-typed pair, so
        a default that lost ``--no-dev`` fails here.
        """
        uv = unattended.find_uv()
        if uv is None:
            _unavailable("uv is not installed")
        staged = built_package / "skills" / "multi-llm"
        env = dict(os.environ)
        env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
        env["UV_PROJECT_ENVIRONMENT"] = str(tmp_path / "venv")
        result = subprocess.run(
            [uv, "run", *unattended.uv_run_args(), "--project", str(staged),
             "--", "python", "-c", "import yaml; print(yaml.__name__)"],
            capture_output=True, text=True, env=env, timeout=600,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "yaml" in result.stdout

    def test_the_no_sync_counter_case_fails_the_documented_way(
        self, built_package, tmp_path
    ):
        """``--no-sync`` with no pre-built venv does not fail cleanly.

        uv **creates an empty environment and runs against it anyway** — no
        uv-level error, no "sync first", just an import failure from inside the
        dispatcher; and the empty venv persists, so every later run repeats it
        identically. That is a different signature from the offline default's,
        which fails inside uv at the download step. Both are documented, and this
        row is what stops the wording drifting away from what uv does.
        """
        uv = unattended.find_uv()
        if uv is None:
            _unavailable("uv is not installed")
        staged = built_package / "skills" / "multi-llm"
        env = dict(os.environ)
        env["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
        env["UV_PROJECT_ENVIRONMENT"] = str(tmp_path / "empty-venv")
        result = subprocess.run(
            [uv, "run", "--frozen", "--no-dev", "--no-sync", "--project",
             str(staged), "--", "python", "-c", "import yaml"],
            capture_output=True, text=True, env=env, timeout=600,
        )
        assert result.returncode != 0
        assert "ModuleNotFoundError" in result.stderr, (
            "the documented --no-sync signature has changed; the README says "
            f"ModuleNotFoundError and uv said:\n{result.stderr}"
        )

    def test_the_tarball_sweep_runs_over_what_ships(self, built_package, tmp_path):
        """The scan reads the finished ``.tgz``, not the staging directory.

        What ``npm pack`` writes is what ships, and on the publish path
        ``prepack`` only re-stages — npm packs afterwards — so a lifecycle hook
        runs too early to see a tarball.
        """
        _need_npm()
        archive = _pack(built_package, tmp_path)
        payload.scan_tarball(archive)  # clean, or this raises


def _pack(package: Path, destination: Path) -> Path:
    result = subprocess.run(
        ["npm", "pack", "--ignore-scripts", "--pack-destination", str(destination)],
        cwd=str(package), capture_output=True, text=True, timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    archives = list(destination.glob("*.tgz"))
    assert len(archives) == 1, f"expected one tarball, got {archives}"
    return archives[0]


def _pack_listing(package: Path):
    result = subprocess.run(
        ["npm", "pack", "--dry-run", "--json", "--ignore-scripts"],
        cwd=str(package), capture_output=True, text=True, timeout=600,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads(result.stdout)
    return [entry["path"] for entry in report[0]["files"]]


# ===========================================================================
# The capability data, the schema and the --check route note
# ===========================================================================

def _hosts_with_a_package_block():
    """Driven from ``capabilities.yaml`` itself, never a literal host list.

    A second host's packaging plan adds a YAML block and inherits this coverage
    with no edit here — which is the whole reason the vocabulary was written as
    a union in the first place.
    """
    from utils import host_capabilities as caps

    document = caps.load()
    return sorted(
        host_id for host_id, host in document["hosts"].items()
        if host.get("package")
    )


class TestPackageBlock:
    def test_at_least_one_host_declares_one(self):
        """Otherwise every row below is vacuously green."""
        assert _hosts_with_a_package_block(), (
            "no host declares a package: block, so this whole class asserts "
            "nothing"
        )

    @pytest.mark.parametrize("host_id", _hosts_with_a_package_block())
    def test_package_block_schema(self, host_id):
        """The union vocabulary, validated the way every other field is.

        A free-form ``{"type": "object"}`` here would be exactly the silent guess
        the schema exists to remove, and ``definitions.host`` is
        ``additionalProperties: false`` — so without the property at all the
        document simply fails to validate.
        """
        jsonschema = pytest.importorskip("jsonschema")
        from utils import host_capabilities as caps

        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        document = caps.load()
        jsonschema.validate(document, schema)

        package = document["hosts"][host_id]["package"]
        node = schema["definitions"]["host"]["properties"]["package"]
        assert node["additionalProperties"] is False
        assert set(node["required"]) == {
            "registry", "name", "config_key", "provides", "update",
            "min_host_version", "invocation",
        }
        assert set(node["properties"]["registry"]["enum"]) == {
            "npm", "codex-marketplace"
        }
        assert set(node["properties"]["update"]["enum"]) == {
            "pinned-spec", "reinstall", "range"
        }
        assert set(node["properties"]["provides"]["items"]["enum"]) == {
            "command", "skill", "tool"
        }
        # `mcp_tool` was retired in favour of `tool`.
        assert "mcp_tool" not in node["properties"]["provides"]["items"]["enum"]
        assert package["invocation"].endswith("."), (
            "invocation is a sentence fragment appended after \"Invoke it \""
        )

    def test_version_is_required_exactly_on_a_pinned_spec(self):
        """``pinned-spec`` is literally "the pin is the upgrade".

        So the pin must exist — while a ``reinstall`` route has no number to
        give and must not be forced to invent one.
        """
        jsonschema = pytest.importorskip("jsonschema")
        from utils import host_capabilities as caps

        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        document = json.loads(json.dumps(caps.load()))
        host = next(iter(_hosts_with_a_package_block()))
        block = document["hosts"][host]["package"]
        block["update"] = "pinned-spec"
        block.pop("version", None)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(document, schema)

        block["update"] = "reinstall"
        jsonschema.validate(document, schema)  # no version needed, and none given

    def test_marketplace_is_conditional_on_the_registry(self):
        """Required on a marketplace route, forbidden elsewhere.

        A stray ``marketplace:`` on an npm block would otherwise validate and
        render nowhere, which is the quietest possible way to be wrong.
        """
        jsonschema = pytest.importorskip("jsonschema")
        from utils import host_capabilities as caps

        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        document = json.loads(json.dumps(caps.load()))
        # An npm block specifically: once codex declares its marketplace block,
        # the first host in sorted order is no longer one this row can stray on.
        host = next(
            h for h in _hosts_with_a_package_block()
            if document["hosts"][h]["package"]["registry"] == "npm"
        )
        block = document["hosts"][host]["package"]

        block["marketplace"] = "somewhere"
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(document, schema)

        block["registry"] = "codex-marketplace"
        block["update"] = "reinstall"
        block.pop("version", None)
        # A reinstall route has no pin to recommend; the npm block carries one
        # once its route is verified.
        block.pop("public_version", None)
        # The other registry-conditional keys a marketplace block requires.
        block.update(repo="owner/repo", ref="release", sparse=["."],
                     write_posture="refuses-under-readonly")
        jsonschema.validate(document, schema)

        block.pop("marketplace")
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(document, schema)

    def test_the_block_and_its_provenance_move_as_a_pair(self):
        """A schema error for a consumer, not only a pytest failure.

        ``additionalProperties: false`` on ``provenance`` rejects an *undeclared*
        row; it does not *require* one when the block is present, because
        ``provenance.required`` is a fixed list that correctly excludes the
        optional keys. Making the pairing a validation error takes the explicit
        conditional this asserts.
        """
        jsonschema = pytest.importorskip("jsonschema")
        from utils import host_capabilities as caps

        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        document = json.loads(json.dumps(caps.load()))
        host = next(iter(_hosts_with_a_package_block()))
        document["hosts"][host]["provenance"].pop("package")
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(document, schema)

    def test_package_is_not_in_the_runtime_floor(self):
        """Optional in the schema means optional at runtime, and vice versa.

        The two lists are mirrored by an existing guard, so they move as a pair
        or not at all — and ``package`` must be in neither: requiring it would
        force a dummy block into every host that has no package route.
        """
        from utils import host_capabilities as caps

        assert "package" not in caps.REQUIRED_HOST_KEYS
        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        assert "package" not in schema["definitions"]["host"]["required"]

    def test_shim_format_gains_no_enum_value(self):
        """The package route writes no shim; the command body is a pack artifact."""
        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        formats = schema["definitions"]["host"]["properties"]["shim"]
        assert "package" not in json.dumps(formats)


class TestGeneratedDocs:
    def test_both_pages_are_byte_identical_to_a_fresh_render(self):
        """The pinned spec in them is generated and cannot be hand-edited."""
        result = subprocess.run(
            [sys.executable, str(SKILL_ROOT / "hosts" / "render_capabilities.py"),
             "--check"],
            capture_output=True, text=True, timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_the_npm_paragraph_reads_as_its_provenance(self):
        """``documented`` names the route; ``verified`` recommends it.

        The docs half of the publish flip is therefore one provenance edit plus
        a re-render, not a prose rewrite — which is what the byte-compare
        forbids.
        """
        from utils import host_capabilities as caps

        # The pre-publish sentence each registry's paragraph must carry. Keyed
        # by registry, so a host is graded against its own wording and a
        # registry with no row here fails loudly instead of passing on another
        # host's sentence.
        not_yet_published = {
            # Every version on npm may be one this host refuses to load.
            "npm": "No published install has been verified on opencode",
            # The ref the install names does not exist until the first publish.
            "codex-marketplace": "It is not yet published",
        }
        page = (REPO_ROOT / "docs" / "hosts.md").read_text(encoding="utf-8")
        lines = page.splitlines()
        for host_id in _hosts_with_a_package_block():
            host = caps.entry(host_id)
            package = host["package"]
            provenance = host["provenance"]["package"]
            registry = package["registry"]
            # Grade the host's own paragraph, not the page: from its heading to
            # the next host heading or section.
            heading = f"**`{host_id}` — install via {registry}"
            starts = [i for i, line in enumerate(lines) if line.startswith(heading)]
            assert len(starts) == 1, (
                f"expected one {heading!r} paragraph, found {len(starts)}"
            )
            end = next(
                (i for i in range(starts[0] + 1, len(lines))
                 if lines[i].startswith(("**`", "## "))),
                len(lines),
            )
            block = "\n".join(lines[starts[0]:end])
            # The last registry-checked `public_version` once the route is
            # verified (TestThePublicPin). Before that npm's paragraph names a
            # local directory and no version.
            spec = package["name"]
            pinned = caps.package_spec_version(host)
            if pinned and provenance != "verified":
                assert f"{spec}@" not in block, (
                    "a paragraph for an unverified route pins a version, which a "
                    "reader would install"
                )
                assert f'"{package["config_key"]}": ["<checkout>/' in block
            else:
                if pinned:
                    spec = f"{spec}@{pinned}"
                assert spec in block, f"the pinned spec {spec!r} is not rendered"
            if provenance == "verified":
                assert "recommended route" in block
                assert "(not yet published)" not in block
                assert "no release for this" not in block
            else:
                assert registry in not_yet_published, (
                    f"no pre-publish sentence recorded for registry {registry!r}"
                )
                assert not_yet_published[registry] in block, (
                    f"{host_id}'s pre-publish paragraph must say plainly that "
                    "the route is not yet published"
                )
                assert "recommended route" not in block

    def test_the_readme_recommends_the_package_only_once_verified(self):
        """Until a registry install is recorded, the README must not recommend it.

        A version from npm that the host refuses to load is an install line that
        does nothing: the entry stays listed and the exit code is 0. Asserted
        positively: the README says that there is no release to use yet and
        gives the `install-host` route, and it pins no version of the package.
        """
        from utils import host_capabilities as caps

        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        for host_id in _hosts_with_a_package_block():
            package = caps.entry(host_id)["package"]
            if caps.entry(host_id)["provenance"]["package"] == "verified":
                assert package["name"] in readme
                continue
            assert UNRELEASED in readme, (
                f"the README does not say that {package['name']} has no usable "
                "release, and its provenance is "
                f"{caps.entry(host_id)['provenance']['package']!r}"
            )
            assert f"install-host {host_id}" in readme, (
                "the README must tell a reader to use the file route, the only "
                "one that works today"
            )


#: What README.md and the generated docs/hosts.md paragraph say while no version
#: on npm works on the supported opencode.
UNRELEASED = "has no release for OpenCode 2 yet"
UNRELEASED_HEADING = "(no release for this opencode yet)"


#: Where step 5 commits its registry-install record, and the canonical name it
#: is committed under. The bootstrap check's ``*-opencode-bootstrap-check.json``
#: is a CI artifact under another name, so this glob never counts one.
RELEASE_RECORDS = SKILL_ROOT / "tests" / "container" / "records"
RELEASE_RECORD_GLOB = "*-opencode-release-network-check*.json"

#: The one validator of those records. Called through its CLI, so this file
#: depends on the contract (``validate --profile release <record>``, exit 0 on
#: an accepted record) and on none of its internals.
REGISTRY_RECORD_CLI = PACKAGE_DIR / "registry_record.py"


def _pinned_spec_hosts():
    """The hosts whose package route pins a version: the only ones a public pin
    applies to (the schema forbids it on every other route)."""
    return [
        host_id for host_id in _hosts_with_a_package_block()
        if caps.entry(host_id)["package"]["update"] == "pinned-spec"
    ]


def _next_patch(version: str) -> str:
    """The release after *version*'s ``x.y.z``, for a candidate one bump ahead."""
    major, minor, patch = re.match(r"(\d+)\.(\d+)\.(\d+)", version).groups()
    return f"{major}.{minor}.{int(patch) + 1}"


def _host_paragraph(page: str, host_id: str, registry: str) -> str:
    """*host_id*'s generated "install via" paragraph on *page*: from its heading
    to the next host heading or section."""
    lines = page.splitlines()
    heading = f"**`{host_id}` — install via {registry}"
    starts = [i for i, line in enumerate(lines) if line.startswith(heading)]
    assert len(starts) == 1, f"expected one {heading!r} paragraph, found {len(starts)}"
    end = next(
        (i for i in range(starts[0] + 1, len(lines))
         if lines[i].startswith(("**`", "## "))),
        len(lines),
    )
    return "\n".join(lines[starts[0]:end])


def _pin_problems(host_id, host, *, readme=None, host_doc=None) -> list:
    """What is wrong with the install pins *readme* and *host_doc* spell for
    *host*'s package, as a list of sentences (empty when nothing is).

    At ``verified`` the version they must name is
    :func:`caps.package_spec_version`'s, which also refuses a public pin that
    disagrees with the provenance row or is newer than the candidate. Each page
    must name that version of the package and no other: a second ``name@<v>`` anywhere on it is a line a user can copy. Before ``verified``
    neither may name any version, and both say that there is no release. A page
    left out (``None``) is not checked, so a fixture render can grade the
    generated block alone.
    """
    package = host["package"]
    name = package["name"]
    provenance = host["provenance"]["package"]
    verified = provenance == "verified"
    pinned = caps.package_spec_version(host)
    expected = {pinned} if verified else set()
    problems = []
    for page, text in (("README.md", readme), ("docs/hosts.md", host_doc)):
        if text is None:
            continue
        found = _package_versions(text, name)
        if found != expected:
            spelled = ", ".join(f"{name}@{v}" for v in sorted(found)) or "no pin"
            problems.append(
                f"{page} names {spelled}; at `{provenance}` it must name "
                + (f"{name}@{pinned} and no other version" if verified else "no version")
            )
    if host_doc is not None:
        unpublished = UNRELEASED_HEADING in _host_paragraph(
            host_doc, host_id, package["registry"]
        )
        if verified and unpublished:
            problems.append(
                f"docs/hosts.md's {host_id} paragraph is `verified` but still "
                "says there is no release"
            )
        if not verified and not unpublished:
            problems.append(
                f"docs/hosts.md's {host_id} paragraph lacks the no-release notice"
            )
    if readme is not None and not verified and UNRELEASED not in readme:
        problems.append("README.md lacks the no-release notice")
    return problems


def _record(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _release_record_problems(
    name, version, *, records=RELEASE_RECORDS, validator=REGISTRY_RECORD_CLI
) -> list:
    """Empty when a committed step-5 record backs ``name@version``.

    With the validator present, a record counts only if
    ``registry_record.py validate --profile release`` accepts it, and it must
    name the version. **Without it this is a floor, not the check**: the record
    names the version, came from the registry (``install_source: npm``) and is
    no rehearsal (``rehearsal: false``). The validator lands with the registry
    work package. Until it does, nothing can promote the route either, so this
    branch only runs from a tree that has neither.
    """
    candidates = sorted(records.glob(RELEASE_RECORD_GLOB))
    if validator is not None and Path(validator).is_file():
        accepted = [
            path for path in candidates
            if subprocess.run(
                [sys.executable, str(validator), "validate", "--profile", "release",
                 str(path)],
                capture_output=True, text=True, timeout=300, cwd=REPO_ROOT,
                stdin=subprocess.DEVNULL,
            ).returncode == 0
        ]
        how = f"that `{Path(validator).name} validate --profile release` accepts"
    else:
        accepted = [
            path for path in candidates
            if _record(path).get("install_source") == "npm"
            and _record(path).get("rehearsal") is False
        ]
        how = (
            "with `install_source: npm` and `rehearsal: false` (registry_record.py "
            "is absent, so that floor stands in for its validation)"
        )
    if any(_record(path).get("version") == version for path in accepted):
        return []
    return [
        f"no committed {RELEASE_RECORD_GLOB} record {how} names {name}@{version} "
        f"({len(candidates)} under {records}); `public_version` moves only after "
        "that version's registry record validates"
    ]


@pytest.fixture
def pin_render(tmp_path, monkeypatch):
    """Render the generated host doc from a COPY of the capability data whose
    opencode package cells and provenance row are replaced. Never the real file.

    ``render(provenance, **cells)`` returns ``(host, page)``; a cell given as
    ``None`` is removed. Each call writes its own base directory, so the per-base
    cache cannot hand one state's document to another.
    """
    import yaml

    monkeypatch.syspath_prepend(str(SKILL_ROOT / "hosts"))
    import render_capabilities as renderer

    caps.clear_cache()
    original = (SKILL_ROOT / caps.CAPABILITIES_FILE).read_text(encoding="utf-8")
    calls = []

    def render(provenance, **cells):
        document = yaml.safe_load(original)
        host = document["hosts"]["opencode"]
        for key, value in cells.items():
            if value is None:
                host["package"].pop(key, None)
            else:
                host["package"][key] = value
        host["provenance"]["package"] = provenance
        base = tmp_path / f"skill-{len(calls)}"
        calls.append(base)
        (base / "hosts").mkdir(parents=True)
        (base / caps.CAPABILITIES_FILE).write_text(
            yaml.safe_dump(document, sort_keys=False), encoding="utf-8"
        )
        return host, renderer.render_host_doc_section(str(base))

    return render


class TestThePublicPin:
    """``package.version`` is the candidate; ``package.public_version`` is what a
    user is told to pin.

    ``version`` follows the shared version at every bump, so once the route is
    verified, a recommendation built from it would name a version npm does not
    serve yet: through the dispatch and the registry check, and indefinitely if
    either fails. On this host that is the silent failure: plugin listed, exit 0,
    nothing loaded. So the recommendation pins ``public_version``, the last
    version whose registry record validated. The schema forbids it until the
    route is verified and requires it from then on, and it never runs ahead of
    the candidate. The npm README is the exception: it ships inside ``version``
    and is read only once npm has it, so it pins ``version``
    (``TestManifest.test_the_package_readme_pins_the_same_version``).
    """

    def test_the_install_pins_follow_the_provenance_row(self):
        """The committed pages, in whichever state the committed row is.

        At ``documented``, ``README.md`` and the generated ``docs/hosts.md`` pin
        no version and say that there is no release. At ``verified`` both pin
        ``public_version`` and no other version, even when ``version`` is newer,
        and a committed step-5 record backs that version.
        """
        hosts = _pinned_spec_hosts()
        assert hosts, "no package route pins a version, so this row grades nothing"
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        host_doc = (REPO_ROOT / "docs" / "hosts.md").read_text(encoding="utf-8")
        for host_id in hosts:
            host = caps.entry(host_id)
            package = host["package"]
            problems = _pin_problems(host_id, host, readme=readme, host_doc=host_doc)
            if host["provenance"]["package"] == "verified":
                problems += _release_record_problems(
                    package["name"], package["public_version"]
                )
            assert not problems, "\n".join(problems)

    def test_the_verified_paragraph_recommends_the_public_pin_until_it_moves(
        self, pin_render
    ):
        """A candidate one release ahead leaves the recommendation where it is,
        and advancing ``public_version`` is the one edit that moves it."""
        public = caps.entry("opencode")["package"]["version"]
        ahead = _next_patch(public)
        name = caps.entry("opencode")["package"]["name"]

        host, page = pin_render("verified", version=ahead, public_version=public)
        assert not _pin_problems("opencode", host, host_doc=page)
        paragraph = _host_paragraph(page, "opencode", "npm")
        assert f"{name}@{public}" in paragraph
        assert "recommended route" in paragraph
        assert f"{name}@{ahead}" not in page, (
            "the verified paragraph recommends the candidate, which npm does not "
            "serve yet"
        )

        host, page = pin_render("verified", version=ahead, public_version=ahead)
        assert not _pin_problems("opencode", host, host_doc=page)
        assert f"{name}@{ahead}" in _host_paragraph(page, "opencode", "npm")
        assert f"{name}@{public}" not in page

        # Before the promotion the same paragraph names no version at all.
        host, page = pin_render("documented", version=ahead, public_version=None)
        assert not _pin_problems("opencode", host, host_doc=page)
        paragraph = _host_paragraph(page, "opencode", "npm")
        assert f"{name}@" not in paragraph
        assert UNRELEASED_HEADING in paragraph
        assert "recommended route" not in paragraph

    def test_the_schema_pairs_the_public_pin_with_the_provenance_row(self):
        """Forbidden until ``verified``, required at it, and only on a pinned
        route; :func:`caps.package_spec_version` refuses exactly what the schema
        does, so a render without the dev extra refuses too."""
        jsonschema = pytest.importorskip("jsonschema")
        schema = json.loads(
            (SKILL_ROOT / "schemas" / "host_capabilities.schema.json")
            .read_text(encoding="utf-8")
        )
        version = caps.entry("opencode")["package"]["version"]

        def variant(host_id, provenance, **cells):
            document = json.loads(json.dumps(caps.load()))
            host = document["hosts"][host_id]
            host["provenance"]["package"] = provenance
            for key, value in cells.items():
                if value is None:
                    host["package"].pop(key, None)
                else:
                    host["package"][key] = value
            return document, host

        cases = [
            ("opencode", "documented", {"public_version": None}, True),
            ("opencode", "documented", {"public_version": version}, False),
            ("opencode", "unknown", {"public_version": version}, False),
            ("opencode", "verified", {"public_version": None}, False),
            ("opencode", "verified", {"public_version": version}, True),
            # A reinstall route has no pin to recommend, verified or not.
            ("codex", "verified", {"public_version": version}, False),
            ("codex", "documented", {"public_version": version}, False),
        ]
        for host_id, provenance, cells, valid in cases:
            document, host = variant(host_id, provenance, **cells)
            label = f"{host_id} at {provenance} with {cells}"
            if valid:
                jsonschema.validate(document, schema)
                caps.package_spec_version(host)
            else:
                with pytest.raises(jsonschema.ValidationError):
                    jsonschema.validate(document, schema)
                with pytest.raises(caps.PackagePinError):
                    caps.package_spec_version(host)
                    pytest.fail(f"package_spec_version accepted {label}")

    def test_the_public_pin_is_never_newer_than_the_candidate(self, pin_render):
        """No JSON Schema keyword compares two versions, so this half is the
        helper's and the renderer's: a public pin ahead of the candidate means
        one was hand-edited past the other, and the render refuses."""
        version = caps.entry("opencode")["package"]["version"]
        ahead = _next_patch(version)
        host = json.loads(json.dumps(caps.entry("opencode")))
        host["provenance"]["package"] = "verified"
        host["package"]["public_version"] = ahead
        with pytest.raises(caps.PackagePinError, match="newer than"):
            caps.package_spec_version(host)
        with pytest.raises(SystemExit, match="newer than"):
            pin_render("verified", public_version=ahead)
        # Equal is the state right after a promotion or an advance.
        host["package"]["public_version"] = version
        assert caps.package_spec_version(host) == version

        # SemVer precedence, not string order: the spec's own example chain,
        # then the two cases a string compare gets wrong.
        chain = [
            "1.0.0-alpha", "1.0.0-alpha.1", "1.0.0-alpha.beta", "1.0.0-beta",
            "1.0.0-beta.2", "1.0.0-beta.11", "1.0.0-rc.1", "1.0.0",
        ]
        keys = [caps._release_precedence(item) for item in chain]
        assert keys == sorted(keys) and len(set(keys)) == len(keys)
        assert caps._release_precedence("0.1.10") > caps._release_precedence("0.1.9")
        assert caps._release_precedence("1.0.0+build.7") == caps._release_precedence("1.0.0")

    def test_the_pin_check_catches_a_stale_hand_written_pin(self):
        """The grader itself, on pages written to fail: a check that cannot go
        red proves nothing about the committed pages it passes."""
        base = json.loads(json.dumps(caps.entry("opencode")))
        name = base["package"]["name"]
        public = base["package"]["version"]
        ahead = _next_patch(public)

        verified = json.loads(json.dumps(base))
        verified["provenance"]["package"] = "verified"
        verified["package"].update(version=ahead, public_version=public)
        # The hand-written pin followed the candidate instead of the public pin.
        stale = f'{{ "plugins": ["{name}@{ahead}"] }}'
        assert any(
            "README.md" in problem
            for problem in _pin_problems("opencode", verified, readme=stale)
        )
        both = f"{name}@{public} then {name}@{ahead}"
        assert _pin_problems("opencode", verified, readme=both)
        assert not _pin_problems(
            "opencode", verified, readme=f'{{ "plugins": ["{name}@{public}"] }}'
        )

        # Pre-promotion, whatever state the committed row is in now.
        documented = json.loads(json.dumps(base))
        documented["provenance"]["package"] = "documented"
        documented["package"].pop("public_version", None)
        documented["package"]["version"] = ahead
        pinned = f'{{ "plugins": ["{name}@{ahead}"] }}'
        assert any(
            "no-release notice" in problem
            for problem in _pin_problems("opencode", documented, readme="nothing")
        )
        assert any(
            "it must name no version" in problem
            for problem in _pin_problems(
                "opencode", documented, readme=f"{UNRELEASED}\n{pinned}"
            )
        )
        assert not _pin_problems("opencode", documented, readme=UNRELEASED)

    def test_the_record_check_needs_a_registry_record_naming_the_version(
        self, tmp_path
    ):
        """Both branches of the record check, on records written to pass and fail.

        The validator branch runs a stand-in that holds the CLI contract
        (``validate --profile release <record>``), so the call this file makes
        is pinned before the real validator exists.
        """
        name, version = "opencode-multi-llm", "0.1.1"
        records = tmp_path / "records"
        records.mkdir()

        def write(stem, **fields):
            path = records / f"{stem}.json"
            path.write_text(json.dumps(fields), encoding="utf-8")
            return path

        def problems(**kwargs):
            return _release_record_problems(name, version, records=records, **kwargs)

        # The floor, the branch a tree without registry_record.py takes.
        assert problems(validator=None), "no record at all passed"
        write("20261101T000000Z-opencode-bootstrap-check",
              version=version, install_source="npm", rehearsal=False)
        assert problems(validator=None), "a bootstrap record counted"
        write("20261101T000001Z-opencode-release-network-check",
              version=version, install_source="npm", rehearsal=True)
        assert problems(validator=None), "a rehearsal counted"
        write("20261101T000002Z-opencode-release-network-check",
              version="0.1.0", install_source="npm", rehearsal=False)
        assert problems(validator=None), "a record for another version counted"
        write("20261101T000003Z-opencode-release-network-check",
              version=version, install_source="file", rehearsal=False)
        assert problems(validator=None), "a non-registry install counted"
        write("20261101T000004Z-opencode-release-network-check",
              version=version, install_source="npm", rehearsal=False)
        assert not problems(validator=None)

        # The validator branch: only what the CLI accepts counts.
        stand_in = tmp_path / "bin" / "registry_record.py"
        stand_in.parent.mkdir()
        stand_in.write_text(textwrap.dedent("""
            import json, sys
            assert sys.argv[1:4] == ["validate", "--profile", "release"], sys.argv
            sys.exit(0 if json.load(open(sys.argv[4])).get("accepted") else 1)
        """), encoding="utf-8")
        assert problems(validator=stand_in), "records the validator refused counted"
        write("20261101T000005Z-opencode-release-network-check",
              version="0.1.0", accepted=True)
        assert problems(validator=stand_in), "an accepted record for another version"
        write("20261101T000006Z-opencode-release-network-check",
              version=version, accepted=True)
        assert not problems(validator=stand_in)


class TestCheckRouteDetection:
    """D5, driven by a fabricated merged config plus a fake cache tree.

    The files, their order and the cache layout are opencode 2.6.7's, measured
    offline: one marker command per config file, and an install from a localhost
    registry.
    """

    #: A plugin for opencode 2, and one published for 1.x.
    CURRENT = "export default { id: 'multi-llm', async setup(ctx) {} }\n"
    OLD = "export const MultiLlm = async (input) => ({ tool: {} })\nexport default MultiLlm\n"

    @classmethod
    def _payload(cls, directory, source=None, *, version="0.2.0", name=None):
        """An installed package at *directory*."""
        name = name or caps.entry("opencode")["package"]["name"]
        (directory / "dist").mkdir(parents=True)
        (directory / "package.json").write_text(json.dumps({
            "name": name, "version": version, "main": "./dist/index.mjs",
            "exports": {".": "./dist/index.mjs"},
        }), encoding="utf-8")
        (directory / "dist" / "index.mjs").write_text(source or cls.CURRENT, encoding="utf-8")
        return directory

    @classmethod
    def _cached(cls, home, spec, source=None, *, stamp="1797949615750", **kwargs):
        """The npm copy of *spec* under *home*'s cache."""
        name = caps.entry("opencode")["package"]["name"]
        return cls._payload(
            home / ".cache" / "opencode" / "npm" / spec / stamp / "node_modules" / name,
            source, **kwargs,
        )

    @pytest.fixture(autouse=True)
    def no_config_above(self, tmp_path, monkeypatch):
        """The walk for a project config starts at the working directory and ends
        at the filesystem root, so a test never starts it in this checkout."""
        project = tmp_path / "cwd"
        project.mkdir()
        monkeypatch.chdir(project)

    @pytest.fixture(autouse=True)
    def ready(self, monkeypatch):
        """Row 5's prerequisites stubbed, as `test_install_host.py`'s `ready`
        does: these tests are about which route row 1 reports, and whether the
        configured runner's CLI happens to be installed on the machine running
        them is not their question. Unstubbed, a runner without it (CI has no
        claude/codex/opencode binary) fails row 5, whose repair names
        `install-host`, and `install()` refuses the shim outright."""
        monkeypatch.setattr(host_install, "find_uv", lambda: "/usr/bin/uv")
        monkeypatch.setattr(host_install, "runner_available", lambda provider: True)
        monkeypatch.setattr(
            host_install, "probe_runner",
            lambda spec, **kwargs: {"auth": "ok", "version": "9.9.9", "problem": ""},
        )

    @pytest.fixture
    def posture(self, tmp_path):
        from utils import host_capabilities as caps

        host_id = "opencode"
        package = caps.entry(host_id)["package"]
        spec = f"{package['name']}@{package['version']}"

        def build(*, declared: bool, resolved: bool, shim: bool):
            home = tmp_path / f"h-{declared}-{resolved}-{shim}"
            (home / ".config" / host_id / "commands").mkdir(parents=True)
            if declared:
                (home / ".config" / host_id / f"{host_id}.json").write_text(
                    json.dumps({package["config_key"]: [spec]}), encoding="utf-8"
                )
            if resolved:
                self._cached(home, spec)
            if shim:
                host_install.install(
                    host_id, scope="global",
                    env={"HOME": str(home), "USERPROFILE": str(home)},
                )
            return home, spec

        return build

    def _check(self, home, **kwargs):
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        env.update({k: os.environ[k] for k in ("PATH",) if k in os.environ})
        return host_install.check("opencode", env=env, **kwargs)

    def test_a_absent_absent_is_byte_unchanged(self, posture):
        """No entry, no route: **nothing is stat-ed**, and the output stands.

        Config-first detection is what makes this true. A cache glob would fire
        on an extracted tree left behind by an uninstall, by an older pin, or by
        a different project's config — and a *false* shadowing warning is worse
        than no warning at all, because warning about shadowing is the whole job.
        """
        home, _ = posture(declared=False, resolved=False, shim=False)
        result = self._check(home)
        assert not result.ok
        assert result.row(host_install.ROW_PRESENT).fix
        assert "install-host" in result.row(host_install.ROW_PRESENT).fix
        assert not any("package" in note for note in result.notes)

    def test_c_declared_and_resolved_reports_the_package_route(self, posture):
        """Row 1 is OK and names the payload; rows 2-4 are not emitted.

        Row 1's question is "is a route present and loadable?", not "is there a
        file?". Answered the old way, an npm user running ``--check`` would be
        told to run ``install-host``, whose command hides the package's.
        """
        home, spec = posture(declared=True, resolved=True, shim=False)
        result = self._check(home)
        row = result.row(host_install.ROW_PRESENT)
        assert row.ok, row.detail
        assert spec in row.detail
        # No repair line at all: there is nothing to repair.
        assert not row.fix
        for number in (2, 3, 4):
            assert result.row(number) is None, f"row {number} was emitted"
        assert result.row(5) is not None, "row 5 is route-independent"
        assert any("installed as a package" in note for note in result.notes)
        # And never the install-host repair, whose command would hide this one.
        assert "install-host" not in json.dumps(
            [row.fix for row in result.rows if row.fix]
        )

    def test_declared_but_unresolved_fails_with_its_own_repair(self, posture):
        """The state a user most needs named, and the one a cache glob cannot see.

        Measured: the spec directory is created *before* resolution is attempted
        and survives every failure as an empty directory — so a probe stopping
        one directory short would report a live route for a package that does not
        exist on the registry. The run itself exits 0.
        """
        home, spec = posture(declared=True, resolved=False, shim=False)
        (home / ".cache" / "opencode" / "npm" / spec).mkdir(parents=True)
        result = self._check(home)
        row = result.row(host_install.ROW_PRESENT)
        assert not row.ok
        assert spec in row.detail
        assert "install-host" not in (row.fix or ""), (
            "an unresolved package route must not be repaired by creating a "
            "second, shadowing file route"
        )
        assert not result.ok, (
            "`rows 1-4 N/A` would report success on a machine whose declared "
            "route never resolved"
        )

    def test_both_routes_present_names_both(self, posture):
        """Rows 1-4 grade the file, and the note says that the file wins.

        opencode 2 lets a command file replace a plugin's command of the same
        name (measured on 2.6.7), and says nothing about it.
        """
        home, spec = posture(declared=True, resolved=True, shim=True)
        result = self._check(home)
        assert result.row(host_install.ROW_PRESENT).ok
        for number in (2, 3, 4, 5):
            assert result.row(number) is not None, f"row {number} is missing"
        note = next(n for n in result.notes if "BOTH routes" in n)
        assert spec in note
        assert "`/multi-llm` runs the file" in note
        assert "uninstall-host" in note, (
            "the note must name a command that exists: there is no "
            "`install-host --uninstall` flag"
        )

    def test_the_route_note_never_changes_the_check(self, posture):
        """Notes are not rows, and this is why it may never be promoted.

        ``install()``'s verify path rolls back on a row failure, so a route note
        that became a row would roll back an install on any machine carrying a
        package route.
        """
        home, _ = posture(declared=True, resolved=True, shim=True)
        result = self._check(home)
        assert result.ok
        # Five rows, still. The count is asserted in the generated docs too.
        assert len(result.rows) == 5
        assert not any(note in [row.detail for row in result.rows]
                       for note in result.notes)

    def test_the_note_fires_on_install_not_only_on_check(self, posture):
        """Ungated by ``path`` — which is the gate easiest to get backwards.

        ``install-host --all`` is the command the docs prescribe after every
        plugin update. Once a package route is live, ``--all`` writes the shim
        that hides its command, and this note is the only thing that says so at
        the moment it happens.
        """
        home, _ = posture(declared=True, resolved=True, shim=False)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        env.update({k: os.environ[k] for k in ("PATH",) if k in os.environ})
        code = host_install.install("opencode", scope="global", env=env)
        assert code == 0
        # `install()` verifies by calling `check()` with `path=` pinned to what
        # it just wrote — the same call re-made here, so the row carve-out is
        # exercised on the install path rather than the standalone one.
        target = host_install.target_location(
            "opencode", "global", env=env
        ).path
        result = host_install.check("opencode", env=env, path=target)
        assert any("BOTH routes" in note for note in result.notes), (
            "installing over a live package route said nothing about it"
        )
        # But the row carve-out stays gated: install() still grades its own file.
        assert result.row(2) is not None and result.row(3) is not None

    def test_an_unparseable_config_detects_no_route(self, posture, tmp_path):
        """Best-effort read, and its failure mode is "no route", never a crash.

        A `--check` that died on someone's trailing comma would be worse than one
        that stays quiet about a route it could not read.
        """
        home = tmp_path / "broken"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        (home / ".config" / "opencode" / "opencode.json").write_text(
            "{ this is not json", encoding="utf-8"
        )
        result = self._check(home)
        assert not any("package" in note.lower() for note in result.notes)

    def test_a_different_package_in_the_config_is_not_our_route(self, tmp_path):
        """The probe matches on **package name**, not on the key being non-empty."""
        home = tmp_path / "other"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps({"plugins": ["some-other-plugin@1.0.0"]}), encoding="utf-8"
        )
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        assert host_install.package_route("opencode", env=env) is None

    def test_an_unpinned_spec_normalizes_to_latest(self, tmp_path):
        """The cache directory is the **normalized** spec, not the config string.

        ``"opencode-multi-llm"`` caches at ``…@latest``. A probe that stat-ed the
        config string would miss every unpinned install.
        """
        from utils import host_capabilities as caps

        package = caps.entry("opencode")["package"]
        home = tmp_path / "unpinned"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps({package["config_key"]: [package["name"]]}), encoding="utf-8"
        )
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        route = host_install.package_route("opencode", env=env)
        assert route is not None
        assert f"{package['name']}@latest" in route.payload.parts
        installed = self._cached(home, f"{package['name']}@latest")
        assert host_install.package_route("opencode", env=env).payload == installed

    def test_xdg_cache_home_is_honoured(self, tmp_path):
        """``$XDG_CACHE_HOME/<host>`` when set, else ``~/.cache/<host>``."""
        from utils import host_capabilities as caps

        package = caps.entry("opencode")["package"]
        home = tmp_path / "xdg"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps({package["config_key"]: [package["name"]]}), encoding="utf-8"
        )
        cache = tmp_path / "elsewhere"
        route = host_install.package_route(
            "opencode",
            env={"HOME": str(home), "USERPROFILE": str(home),
                 "XDG_CACHE_HOME": str(cache)},
        )
        assert route is not None
        assert str(route.payload).startswith(str(cache / "opencode"))

    # -- The config files, in the order opencode reads them ------------------
    #
    # A probe that misses one answers "no route" for a user who has one, and row 1
    # then fails with the `install-host` repair, whose command hides the package's.

    def _declaration(self, directory, *, name="opencode.json"):
        """A config file at *directory* declaring the real package spec."""
        from utils import host_capabilities as caps

        package = caps.entry("opencode")["package"]
        spec = f"{package['name']}@{package['version']}"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(
            json.dumps({package["config_key"]: [spec]}), encoding="utf-8"
        )
        return spec

    def test_opencode_config_env_names_the_file_that_is_read(self, tmp_path):
        """`$OPENCODE_CONFIG` is one more file, whatever its name."""
        home = tmp_path / "env-file"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        elsewhere = tmp_path / "somewhere"
        spec = self._declaration(elsewhere, name="my-opencode.json")
        env = {
            "HOME": str(home), "USERPROFILE": str(home),
            "OPENCODE_CONFIG": str(elsewhere / "my-opencode.json"),
        }
        route = host_install.package_route("opencode", env=env)
        assert route is not None and route.spec == spec
        assert route.declared_in == elsewhere / "my-opencode.json"

    def test_opencode_config_dir_env_is_probed(self, tmp_path):
        """`$OPENCODE_CONFIG_DIR` replaces the global directory: what the default
        one declares is not in force."""
        home = tmp_path / "env-dir"
        self._declaration(home / ".config" / "opencode")
        redirected = tmp_path / "redirected"
        spec = self._declaration(redirected)
        env = {
            "HOME": str(home), "USERPROFILE": str(home),
            "OPENCODE_CONFIG_DIR": str(redirected),
        }
        route = host_install.package_route("opencode", env=env)
        assert route is not None and route.spec == spec
        assert route.declared_in == redirected / "opencode.json"

    def test_a_dot_opencode_directory_counts_only_on_the_walk_up(self, tmp_path):
        """`~/.opencode` is a project directory like any other: read for a project
        under the home, and not for one elsewhere."""
        home = tmp_path / "dot-dir"
        (home / "code").mkdir(parents=True)
        self._declaration(home / ".opencode")
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        inside = host_install.package_route("opencode", env=env, project_root=home / "code")
        assert inside is not None
        assert inside.declared_in == home / ".opencode" / "opencode.json"
        assert host_install.package_route("opencode", env=env) is None

    def test_a_project_declaration_is_found_from_a_subdirectory(self, tmp_path):
        """The project `.opencode` belongs to the *tree*, not to one directory."""
        home = tmp_path / "walk-home"
        (home / ".config" / "opencode" / "commands").mkdir(parents=True)
        project = tmp_path / "tree"
        (project / ".git").mkdir(parents=True)
        spec = self._declaration(project / ".opencode")
        deep = project / "a" / "b" / "c"
        deep.mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        route = host_install.package_route("opencode", env=env, project_root=deep)
        assert route is not None and route.spec == spec
        assert route.declared_in == project / ".opencode" / "opencode.json"

    @pytest.mark.parametrize("name", ["opencode.json", "opencode.jsonc"])
    def test_a_config_at_the_project_root_is_found(self, tmp_path, name):
        """`opencode.json` beside the code, not only inside `.opencode/`."""
        home = tmp_path / "root-home"
        home.mkdir()
        project = tmp_path / "root-tree"
        spec = self._declaration(project, name=name)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        route = host_install.package_route("opencode", env=env, project_root=project)
        assert route is not None and route.spec == spec
        assert route.declared_in == project / name

    def test_the_upward_walk_goes_past_the_worktree_root(self, tmp_path):
        """opencode reads every directory up to the filesystem root, so a config
        above the repository is in force there."""
        home = tmp_path / "stop-home"
        home.mkdir()
        outside = tmp_path / "outside"
        self._declaration(outside / ".opencode")
        project = outside / "tree"
        (project / ".git").mkdir(parents=True)
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        route = host_install.package_route("opencode", env=env, project_root=project)
        assert route is not None
        assert route.declared_in == outside / ".opencode" / "opencode.json"

    # -- The entries ----------------------------------------------------------

    def _route(self, tmp_path, config, *, project=None):
        """The route for a global config document (and a project one)."""
        home = tmp_path / "entries"
        (home / ".config" / "opencode").mkdir(parents=True, exist_ok=True)
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps(config), encoding="utf-8")
        root = tmp_path / "entries-project"
        root.mkdir(exist_ok=True)
        if project is not None:
            (root / "opencode.json").write_text(json.dumps(project), encoding="utf-8")
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        return host_install.package_route("opencode", env=env, project_root=root)

    def test_both_keys_and_every_entry_shape_declare_the_package(self, tmp_path):
        name = caps.entry("opencode")["package"]["name"]
        spec = f"{name}@0.2.0"
        for config in (
            {"plugins": [spec]},
            {"plugin": [spec]},
            {"plugins": [{"package": spec, "options": {"a": 1}}]},
            {"plugin": [[spec, {"a": 1}]]},
            {"plugin": ["other"], "plugins": ["another", spec]},
        ):
            route = self._route(tmp_path, config)
            assert route is not None and route.spec == spec, config
        for config in ({"plugins": [[spec, {}]]}, {"plugins": spec}, {"plugins": [{}, 3, None]}):
            assert self._route(tmp_path, config) is None, config

    def test_the_newest_install_of_a_spec_is_the_payload(self, tmp_path):
        """`opencode plugin update` installs beside the old copy."""
        name = caps.entry("opencode")["package"]["name"]
        home = tmp_path / "entries"
        self._cached(home, f"{name}@latest", stamp="999", version="0.2.0")
        newest = self._cached(home, f"{name}@latest", stamp="1000", version="0.3.0")
        (home / ".cache" / "opencode" / "npm" / f"{name}@latest" / "2000").mkdir()
        route = self._route(tmp_path, {"plugins": [name]})
        assert (route.payload, route.version, route.resolved) == (newest, "0.3.0", True)

    @pytest.mark.parametrize("form", ["absolute", "file-url", "relative", "home"])
    def test_a_local_package_directory_is_a_package_route(self, tmp_path, form):
        """A relative path resolves from the config file that names it."""
        built = tmp_path / "a build"
        if form == "relative":
            built = tmp_path / "entries" / ".config" / "opencode" / "pkg"
        elif form == "home":
            built = tmp_path / "entries" / "pkg"
        self._payload(built)
        spec = {"absolute": str(built), "file-url": built.as_uri(),
                "relative": "./pkg", "home": "~/pkg"}[form]
        route = self._route(tmp_path, {"plugins": [spec]})
        assert route is not None and route.resolved and not route.outdated
        assert (route.spec, route.payload, route.version) == (spec, built, "0.2.0")

    def test_a_local_directory_of_another_package_is_not_ours(self, tmp_path):
        built = self._payload(tmp_path / "other-build", name="something-else")
        assert self._route(tmp_path, {"plugins": [str(built), str(tmp_path / "absent")]}) is None

    def test_a_package_in_a_plugins_directory_needs_no_entry(self, tmp_path):
        """opencode loads it from its config directories, and does not look beside
        a project-root config."""
        project = tmp_path / "entries-project"
        self._payload(project / "plugins" / "pkg")
        assert self._route(tmp_path, {}, project={}) is None
        found = self._payload(project / ".opencode" / "plugins" / "pkg")
        route = self._route(tmp_path, {}, project={})
        assert route is not None and route.payload == found

    def test_a_minus_entry_switches_the_plugin_off(self, tmp_path):
        name = caps.entry("opencode")["package"]["name"]
        entry = f"{name}@0.2.0"
        for config, project, enabled in (
            ({"plugins": [entry, "-multi-llm"]}, None, False),
            ({"plugins": [entry, "-*"]}, None, False),
            ({"plugins": [entry]}, {"plugins": ["-multi-llm"]}, False),
            ({"plugins": [entry, "-multi-llm", "multi-llm"]}, None, True),
            ({"plugins": [entry, "-something.*"]}, None, True),
            ({"plugins": [entry, f"-{name}"]}, None, True),
        ):
            route = self._route(tmp_path, config, project=project or {})
            assert route.enabled is enabled, (config, project)

    def test_a_switched_off_plugin_does_not_answer_row_1(self, tmp_path):
        home = tmp_path / "off"
        (home / ".config" / "opencode").mkdir(parents=True)
        built = self._payload(tmp_path / "off-build")
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps({"plugins": [str(built), "-multi-llm"]}), encoding="utf-8")
        result = self._check(home)
        row = result.row(host_install.ROW_PRESENT)
        assert not row.ok and "install-host opencode" in row.fix
        assert any("switches the plugin off" in note for note in result.notes)

    def test_the_first_declaration_that_can_load_is_the_route(self, tmp_path):
        """opencode refuses a second plugin with the same id, and one it cannot
        load has none."""
        name = caps.entry("opencode")["package"]["name"]
        first = self._payload(tmp_path / "first")
        second = self._payload(tmp_path / "second")
        old = self._payload(tmp_path / "old", self.OLD)
        route = self._route(
            tmp_path, {"plugins": [str(first)]}, project={"plugins": [str(second)]})
        assert route.payload == first
        route = self._route(
            tmp_path, {"plugins": [f"{name}@0.2.0", str(old)]}, project={"plugins": [str(second)]})
        assert route.payload == second
        assert self._route(
            tmp_path, {"plugin": [str(second)], "plugins": [str(first)]}, project={}
        ).payload == second, "`plugin` entries are processed before `plugins`"

    def test_a_build_for_opencode_1_is_reported_as_not_loading(self, tmp_path):
        """Every version published up to 0.1.17: installed, and no way in."""
        name = caps.entry("opencode")["package"]["name"]
        home = tmp_path / "v1"
        (home / ".config" / "opencode").mkdir(parents=True)
        spec = f"{name}@0.1.9"
        (home / ".config" / "opencode" / "opencode.json").write_text(
            json.dumps({"plugin": [spec]}), encoding="utf-8")
        self._cached(home, spec, self.OLD, version="0.1.9")
        result = self._check(home)
        row = result.row(host_install.ROW_PRESENT)
        assert not row.ok and spec in row.detail and "does not load" in row.detail
        assert f"remove the '{spec}' entry" in row.fix and "install-host opencode" in row.fix
        note = next(note for note in result.notes if spec in note)
        assert "refuses to load" in note and "(0.1.9)" in note
        assert "installed as a package" not in note

    @pytest.mark.parametrize("installed", [False, True], ids=["directory", "npm"])
    def test_a_package_without_its_entry_file_is_not_a_way_in(self, tmp_path, installed):
        """A checkout's package directory before its build, or an npm copy that lost
        the file. Not resolved, and not called a build for an older opencode: only
        an entry file that was read decides that."""
        name = caps.entry("opencode")["package"]["name"]
        home = tmp_path / "entries"
        spec = f"{name}@0.2.0"
        if installed:
            built = self._cached(home, spec)
        else:
            built = self._payload(tmp_path / "bare")
            spec = str(built)
        missing = built / "dist" / "index.mjs"
        missing.unlink()
        route = self._route(tmp_path, {"plugins": [spec]})
        assert (route.resolved, route.outdated, route.missing_entry) == (False, False, missing)
        result = self._check(home)
        row = result.row(host_install.ROW_PRESENT)
        assert not row.ok and str(missing) in row.detail
        assert not re.search(r"\bolder\b", row.detail)  # macOS: /private/var/folders/...
        assert "install-host" not in row.fix
        if installed:
            copy = home / ".cache" / "opencode" / "npm" / spec
            assert f"delete {copy}," in row.fix and "opencode-package" not in row.fix
        else:
            assert "make opencode-package" in row.fix and "delete" not in row.fix
        note = next(note for note in result.notes if spec in note)
        assert str(missing) in note and "is not installed" not in note

    def test_a_complete_package_declared_later_beats_one_without_its_entry(self, tmp_path):
        bare = self._payload(tmp_path / "bare")
        (bare / "dist" / "index.mjs").unlink()
        whole = self._payload(tmp_path / "whole")
        route = self._route(tmp_path, {"plugins": [str(bare), str(whole)]})
        assert route.payload == whole and route.missing_entry is None

    # -- The two switches that are no file -------------------------------------

    PROJECT_SWITCH = "OPENCODE_DISABLE_PROJECT_CONFIG"
    INLINE = "OPENCODE_CONFIG_CONTENT"

    def _env_route(self, tmp_path, project, **variables):
        home = tmp_path / "switch-home"
        env = {"HOME": str(home), "USERPROFILE": str(home), **variables}
        return host_install.package_route("opencode", env=env, project_root=project)

    @pytest.mark.parametrize("value, off", [
        ("1", True), ("true", True), ("TRUE", True), ("True", True),
        ("", False), ("0", False), ("false", False), ("yes", False), (" 1", False),
    ])
    def test_the_project_switch_hides_what_the_project_declares(self, tmp_path, value, off):
        """The values are the ones opencode 2.6.7 takes (its own ``GET /api/config``
        with each of them)."""
        project = tmp_path / "repo" / "sub"
        self._declaration(project)
        self._declaration(project.parent / ".opencode")
        route = self._env_route(tmp_path, project, **{self.PROJECT_SWITCH: value})
        assert (route is None) is off

    def test_the_project_switch_leaves_the_users_own_config(self, tmp_path):
        spec = self._declaration(tmp_path / "switch-home" / ".config" / "opencode")
        route = self._env_route(tmp_path, tmp_path, **{self.PROJECT_SWITCH: "1"})
        assert route.spec == spec

    def test_the_project_switch_hides_a_project_shim(self, tmp_path):
        """opencode started with it does not load the project's commands either
        (measured on 2.6.7), so such a shim is no way in and hides nothing."""
        home, project = tmp_path / "shim-home", tmp_path / "shim-repo"
        project.mkdir()
        env = {"HOME": str(home), "USERPROFILE": str(home)}
        host_install.install("opencode", scope="project", env=env, project_root=project)
        shim = project / ".opencode" / "commands" / "multi-llm.md"
        assert shim.is_file()

        def check(**extra):
            return host_install.check(
                "opencode", env={**env, **extra}, project_root=project)

        assert check().row(host_install.ROW_PRESENT).ok
        off = check(**{self.PROJECT_SWITCH: "1"})
        assert not off.row(host_install.ROW_PRESENT).ok and off.loaded is None
        assert [copy.path for copy in off.copies] == [shim], "the file is still reported"
        note = next(note for note in off.notes if self.PROJECT_SWITCH in note)
        assert str(shim) in note
        # With a package declared, the shim does not hide its command.
        self._declaration(home / ".config" / "opencode")
        self._cached(home, "{name}@{version}".format(**caps.entry("opencode")["package"]))
        assert any("BOTH routes" in note for note in check().notes)
        both = check(**{self.PROJECT_SWITCH: "1"})
        assert both.row(host_install.ROW_PRESENT).ok
        assert not any("BOTH routes" in note for note in both.notes)
        # A global shim is read whatever the switch says.
        host_install.install("opencode", scope="global", env=env)
        assert check(**{self.PROJECT_SWITCH: "1"}).loaded.scope == "global"

    @pytest.mark.parametrize("document", [
        '{{"plugins": ["{spec}"]}}',
        '{{"plugins": [{{"package": "{spec}", "options": {{}}}}]}}',
        '{{"plugin": ["{spec}"]}}',
        '{{ // a comment\n "plugins": ["{spec}",], }}',
    ])
    def test_the_inline_config_declares_a_package(self, tmp_path, document):
        name = caps.entry("opencode")["package"]["name"]
        spec = f"{name}@0.2.0"
        payload = self._cached(tmp_path / "switch-home", spec)
        inline = {self.INLINE: document.format(spec=spec)}
        route = self._env_route(tmp_path, tmp_path, **inline)
        assert (route.spec, route.payload, route.resolved) == (spec, payload, True)
        # Named by its variable: there is no such file to open.
        assert str(route.declared_in) == f"${self.INLINE}"
        note = host_install.package_route_note("opencode", route, file_present=False)
        assert note.startswith(f"installed as a package: ${self.INLINE} lists '{spec}'")
        # The project switch does not reach it (measured on 2.6.7).
        assert self._env_route(tmp_path, tmp_path, **inline, **{self.PROJECT_SWITCH: "1"})

    def test_the_inline_config_is_read_after_every_file(self, tmp_path):
        name = caps.entry("opencode")["package"]["name"]
        self._cached(tmp_path / "switch-home", f"{name}@0.2.0")
        self._cached(tmp_path / "switch-home", f"{name}@0.3.0")
        project = tmp_path / "repo"
        project.mkdir()

        def route(files, inline):
            (project / "opencode.json").write_text(
                json.dumps({"plugins": files}), encoding="utf-8")
            return self._env_route(
                tmp_path, project, **{self.INLINE: json.dumps({"plugins": inline})})

        assert route([f"{name}@0.2.0"], ["-multi-llm"]).enabled is False
        assert route([f"{name}@0.2.0", "-multi-llm"], ["multi-llm"]).enabled is True
        first = route([f"{name}@0.2.0"], [f"{name}@0.3.0"])
        assert first.spec == f"{name}@0.2.0"
        assert first.declared_in == project / "opencode.json"

    def test_an_unreadable_inline_config_declares_nothing(self, tmp_path):
        for text in ("{", "[]", "null", "  "):
            assert self._env_route(tmp_path, tmp_path, **{self.INLINE: text}) is None, text

    def test_a_relative_inline_spec_starts_from_the_working_directory(self, tmp_path):
        """Not from the worktree root nor from a config directory (measured on
        2.6.7 with the same directory in each of them)."""
        project = tmp_path / "repo" / "sub"
        self._payload(tmp_path / "repo" / "pkg")
        inline = {self.INLINE: json.dumps({"plugins": ["./pkg"]})}
        assert self._env_route(tmp_path, project, **inline) is None
        here = self._payload(project / "pkg")
        assert self._env_route(tmp_path, project, **inline).payload == here

    def test_only_the_hosts_own_directory_is_searched_for_packages(self, tmp_path):
        """A project inside some other dot directory: its ``plugins/`` is nobody's."""
        above = tmp_path / ".worktrees"
        self._payload(above / "plugins" / "pkg")
        project = above / "repo"
        project.mkdir()
        assert self._env_route(tmp_path, project) is None

    # -- Two states of the config files themselves -----------------------------

    def test_an_ignored_config_json_is_named_and_never_renamed(self, tmp_path):
        home = tmp_path / "old-config"
        directory = home / ".config" / "opencode"
        directory.mkdir(parents=True)
        old = directory / "config.json"
        old.write_text('{"model": "x/y"}', encoding="utf-8")
        note = next(n for n in self._check(home).notes if "is ignored" in n)
        assert str(old) in note and str(directory / "opencode.json") in note
        assert old.is_file() and not (directory / "opencode.json").exists()
        (directory / "opencode.jsonc").write_text("{}", encoding="utf-8")
        assert not any("is ignored" in n for n in self._check(home).notes)

    def test_the_ignored_config_follows_the_directory_in_force(self, tmp_path):
        home, moved, xdg = tmp_path / "h", tmp_path / "moved", tmp_path / "xdg"
        for directory in (moved, xdg / "opencode"):
            directory.mkdir(parents=True)
            (directory / "config.json").write_text("{}", encoding="utf-8")
        env = {"HOME": str(home), "XDG_CONFIG_HOME": str(xdg)}
        assert str(xdg) in host_install.ignored_config("opencode", env=env)
        env["OPENCODE_CONFIG_DIR"] = str(moved)
        assert str(moved) in host_install.ignored_config("opencode", env=env)

    @pytest.mark.skipif(os.name == "nt", reason="the fake opencode is a shell script")
    def test_doctor_and_init_name_the_ignored_config_too(self, tmp_path, monkeypatch, capsys):
        import init_config
        from utils import doctor, provider_registry

        binaries = tmp_path / "bin"
        binaries.mkdir()
        fake = binaries / "opencode"
        fake.write_text("#!/bin/sh\necho 'opencode v9.9.9'\n", encoding="utf-8")
        fake.chmod(0o755)
        old = tmp_path / "xdg" / "opencode" / "config.json"
        old.parent.mkdir(parents=True)
        old.write_text("{}", encoding="utf-8")
        monkeypatch.setenv("PATH", str(binaries))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
        provider_registry._config = None
        try:
            warnings = doctor.collect(budget_s=5, fresh=True)["warnings"]
            assert [w for w in warnings if w.startswith(f"opencode: {old} is ignored")], warnings
            monkeypatch.setattr(init_config, "_available_providers", lambda cfg: ["opencode"])
            assert init_config.main(["--dir", str(tmp_path / "cwd")]) == 0
            assert f"NOTE: {old} is ignored" in capsys.readouterr().out
        finally:
            provider_registry._config = None

    def test_a_redirected_config_directory_is_named(self, tmp_path):
        """A global shim is not loaded by an opencode started with the variable."""
        env = {"HOME": str(tmp_path), "OPENCODE_CONFIG_DIR": str(tmp_path / "dir")}
        note = host_install.redirected_commands("opencode", env=env)
        assert str(tmp_path / "dir" / "commands") in note and "--project" in note
        assert host_install.redirected_commands("opencode", env={"HOME": str(tmp_path)}) == ""

    def test_a_declaration_in_an_env_config_keeps_row_1_off_install_host(
        self, tmp_path
    ):
        """The whole point: no `install-host` repair for a package user.

        Without the env sources in the probe set this row FAILed and told the
        user to install the shim that hides the package's command.
        """
        home = tmp_path / "row-one"
        home.mkdir()
        spec = self._declaration(tmp_path / "elsewhere", name="mine.json")
        self._cached(home, spec)
        result = host_install.check("opencode", env={
            "HOME": str(home), "USERPROFILE": str(home),
            "OPENCODE_CONFIG": str(tmp_path / "elsewhere" / "mine.json"),
        })
        row = result.row(host_install.ROW_PRESENT)
        assert row.ok, row.detail
        assert not row.fix
        assert any("installed as a package" in note for note in result.notes)


# ===========================================================================
# Route-keyed promotion — without which Phase 5's own promotion cannot run
# ===========================================================================

class TestRoutePromotion:
    """The harness must not credit one route with the other's evidence."""

    def _row(self, **kwargs):
        from tests.container import harness

        defaults = dict(
            row_id="r", lane="host", host="opencode", creds="openrouter",
            command="review-plan plans/x.md --host opencode --yes "
                    "--exec-subagents --detach",
        )
        defaults.update(kwargs)
        return harness.Row(**defaults)

    def _result(self, row, out_dir, *, receipts=2, done=True,
                install_source=None):
        """A real bundle on disk, because ``RowResult``'s evidence is read from
        one — a stubbed attribute would grade a shape the harness never uses."""
        from tests.container import harness

        receipt_dir = out_dir / "receipts" / row.row_id
        receipt_dir.mkdir(parents=True, exist_ok=True)
        for index in range(receipts):
            (receipt_dir / f"{index}.receipt.json").write_text(
                json.dumps({"argv": ["multi_llm.py", "review-plan"]}),
                encoding="utf-8",
            )
        (out_dir / "run-states.json").write_text(
            json.dumps(
                {"review-plan": {"state": "done" if done else "running"}}
            ),
            encoding="utf-8",
        )
        if install_source:
            (out_dir / "plugin-install.json").write_text(
                json.dumps({"install_source": install_source}),
                encoding="utf-8",
            )
        return harness.RowResult(
            row=row, exit_code=0, wall_clock_s=1.0, out_dir=out_dir,
        )

    def test_promotion_is_route_keyed(self, tmp_path):
        """A package row promotes ``package`` and the neutral cells, never the
        four file-route ones; a file row keeps today's set and can never reach
        ``package``.

        Under a route-blind field set the plugin row — which writes no shim at
        all — would propose promotions for ``shim``, ``install_paths``,
        ``arguments`` and ``reload``, describing a file at a path it never
        touched. That is the same class of false promotion the
        ``documented_invocation`` carve-out exists to stop.
        """
        from tests.container import harness

        file_row = self._row(route="file")
        package_row = self._row(route="package")

        file_fields = harness.promotable_fields(
            file_row, self._result(file_row, tmp_path / "file")
        )
        # `package` is keyed on the recorded install source (rule j): only a
        # Git-route install is evidence for it, so this half records one.
        package_fields = harness.promotable_fields(
            package_row,
            self._result(package_row, tmp_path / "package",
                         install_source="git"),
        )

        file_only = {"shim", "install_paths", "arguments", "reload"}
        assert file_only <= file_fields
        assert "package" not in file_fields, (
            "a file row reached `package`, which it is no evidence for"
        )

        assert "package" in package_fields
        assert not (file_only & package_fields), (
            f"a package row proposed file-route cells: "
            f"{sorted(file_only & package_fields)}"
        )
        # The behavioural cells are genuinely route-neutral: what the host does
        # once the skill is reachable does not depend on how it became reachable.
        assert {"detach", "subagents", "multi_turn"} <= package_fields

        # The refusal half: the same green row from a local build keeps the
        # behavioural cells and never reaches `package`.
        local_fields = harness.promotable_fields(
            package_row, self._result(package_row, tmp_path / "local")
        )
        assert "package" not in local_fields
        assert {"detach", "subagents", "multi_turn"} <= local_fields

    def test_the_default_route_is_file(self):
        """Every row written before a package route existed stays a file row."""
        from tests.container import harness

        assert harness.Row(row_id="r", lane="host", host="opencode").route == "file"

    def test_a_package_row_with_no_receipts_promotes_nothing_about_the_package(
        self, tmp_path
    ):
        """``package`` needs the same two-part evidence a receipt gives a shim:
        the payload was found *and* the dispatcher really ran."""
        from tests.container import harness

        row = self._row(route="package")
        assert "package" not in harness.promotable_fields(
            row, self._result(row, tmp_path, receipts=0, install_source="git")
        )

    def test_the_record_schema_admits_route(self):
        """``rows[]`` is ``additionalProperties: false``.

        So without the property a package row's record is a **refused write**,
        not a record missing a column — which is why the schema change lands with
        the field rather than after it.
        """
        jsonschema = pytest.importorskip("jsonschema")

        schema = json.loads(
            (SKILL_ROOT / "tests" / "container" / "records" /
             "record.schema.json").read_text(encoding="utf-8")
        )
        rows = schema["properties"]["rows"]["items"]
        assert rows["additionalProperties"] is False
        assert set(rows["properties"]["route"]["enum"]) == {"file", "package"}
        assert "route" not in rows.get("required", []), (
            "absent must mean `file`, or every existing record becomes invalid"
        )
        # And a record carrying it validates.
        document = {
            "schema_version": 1, "started_at": "20260101T000000Z",
            "ended_at": "20260101T000100Z", "lane": "host",
            "image": {"tag": "x"}, "egress": "none", "outcome": "pass",
            "promotions": [],
            "rows": [{"row_id": "r", "outcome": "pass", "route": "package"}],
        }
        try:
            jsonschema.validate(document, schema)
        except jsonschema.ValidationError as exc:
            if "route" in str(exc):
                raise
            # Other required top-level keys are this fixture's problem, not the
            # property's; what matters is that `route` itself is admitted.
            assert "'route'" not in str(exc)


# ===========================================================================
# Route-keyed staging — the other half, in the container's own entrypoint
# ===========================================================================

class TestRouteStaging:
    """A package row must never carry the FILE shim, and this is where that is
    pinned.

    `entrypoint.stage_host` runs `install-host <host> --global`, which writes the
    shim. Run it on a package row and the row has two command sources at once:
    opencode's `config` hook then overwrites the file entry wholesale and
    silently, so a plugin that never loaded still produces receipts and the row
    promotes `package` on the file route's evidence — the exact false promotion
    `Row.route` exists to stop. Worse, it fails *safe-looking*: green.

    Two independent ways that returns, so two rows. The guard can be deleted, and
    a call site can quietly stop passing the route — a three-argument function
    with a `file` default swallows the second silently.
    """

    @pytest.mark.parametrize("host", ["opencode", "codex", "claude-code"])
    def test_a_package_row_stages_nothing_at_all(self, tmp_path, monkeypatch, host):
        """No command dispatched, and not one byte written into the host's
        ``$HOME`` — the claude-code leg symlinks the skill tree *before* it
        dispatches, so the exit code alone would not have caught it."""
        # The entrypoint is the Linux image's driver and imports POSIX-only
        # modules (fcntl, pty, termios) at load: on a runner without them there
        # is no entrypoint to stage anything with.
        pytest.importorskip(
            "fcntl",
            reason="tests/container/entrypoint.py runs only in the Linux image "
                   "(POSIX-only imports)",
        )
        from tests.container import entrypoint

        dispatched = []
        monkeypatch.setattr(
            entrypoint, "dispatch",
            lambda *a, **k: dispatched.append((a, k)) or 0)

        home = tmp_path / "home"
        home.mkdir()
        assert entrypoint.stage_host(host, home, "package") == 0
        assert not dispatched, (
            f"route=package dispatched {dispatched!r}; `install-host "
            f"{host} --global` writes the file shim")
        assert list(home.iterdir()) == [], (
            f"route=package wrote {sorted(p.name for p in home.iterdir())} "
            f"into the host's $HOME")

    def test_every_call_site_passes_the_row_route(self):
        """Over `main`'s AST, because both call sites only execute inside a
        container: a defaulted call is `route="file"`, which is the bug back.

        Read as text, never imported: the module's POSIX-only imports would
        skip this row on a runner that can perfectly well parse it."""
        entrypoint = Path(__file__).parent / "container" / "entrypoint.py"
        main = next(node for node in ast.walk(source_tree(entrypoint))
                    if isinstance(node, ast.FunctionDef) and node.name == "main")
        calls = [node for node in ast.walk(main)
                 if isinstance(node, ast.Call)
                 and getattr(node.func, "id", None) == "stage_host"]
        assert calls, "`main` no longer stages the host at all"
        for call in calls:
            passed = ([ast.unparse(arg) for arg in call.args[2:]]
                      + [ast.unparse(kw.value) for kw in call.keywords
                         if kw.arg == "route"])
            assert passed == ["args.route"], (
                f"stage_host at line {call.lineno} passes {passed!r} as its "
                f"route, so a package row would stage the file shim")


# ===========================================================================
# The publish gate
# ===========================================================================

class TestPublishGate:
    """``make opencode-publish`` refuses unless the full gate passed on **these
    exact bytes** — and each refusal names which condition it was.

    A gate is worth nothing if the publish command can skip it, and a refusal
    nobody can act on is nearly as bad: "the gate is red" must never be the same
    message as "you edited a file since". The stamp is schema 2 since the gate
    began reading evidence: these rows stamp from a complete gate session
    (``GateRun``, every row written through ``release_gate.py``'s own graders in
    a temp tree), and ``test_opencode_release_gate.py`` carries the gate's own
    refusals.
    """

    @pytest.fixture
    def staged(self, tmp_path, monkeypatch):
        """A full staged package in a temp directory, with its stamp.

        ``allow_dirty`` is passed explicitly, never through the environment:
        neither ``write_stamp`` nor ``check_stamp`` reads the env var, precisely
        so a developer who exported it once cannot stamp — and therefore publish
        — from a dirty tree.
        """
        from tests.test_opencode_release_gate import GateRun

        run = GateRun(tmp_path, monkeypatch)
        run.full()
        run.stamp()
        return run.package

    def test_a_matching_full_stamp_permits_a_publish(self, staged):
        assert pkg_build.check_stamp(staged, allow_dirty=True) is None

    def test_the_stamp_helpers_ignore_the_dirty_environment_variable(
        self, tmp_path, monkeypatch
    ):
        """The env var reaches npm's `prepack` hook; it must not reach here.

        The refusal is *forced*, not borrowed from whatever state this checkout
        happens to be in. With the real ``assert_clean`` the row only fails on a
        dirty working tree and passes vacuously on a clean one — CI's fresh
        clone, or this branch once it is committed — which is the opposite of a
        guard. Patching the clean check to always refuse makes the assertion the
        one the docstring claims: ``write_stamp`` *reached* the clean check,
        which happens only when the env var failed to turn ``allow_dirty`` on.
        A gate session is begun first, because the stamp refuses a missing one
        before it builds anything.
        """
        from tests.test_opencode_release_gate import gate

        monkeypatch.setattr(gate, "dirty_paths", lambda root=None: [])
        evidence = tmp_path / "gate"
        gate.begin_session(evidence)
        reached = []

        def refuse(root, prefix):
            reached.append(prefix)
            raise payload.PayloadError(
                f"refusing to stage from a dirty tree — 1 change(s) under {prefix}"
            )

        monkeypatch.setattr(payload, "assert_clean", refuse)
        monkeypatch.setenv(pkg_build.ALLOW_DIRTY_ENV, "1")
        with pytest.raises(payload.PayloadError, match="dirty tree"):
            pkg_build.write_stamp(tmp_path / "nope", timestamp="x", evidence_dir=evidence)
        assert reached, (
            "write_stamp never ran the clean check, so the environment "
            "variable reached it after all"
        )

    def test_publish_is_gated_on_the_a4_check(self, staged, tmp_path):
        """Missing, CI-tier, schema-1, partial, stale and wrong-version stamps,
        each with its own reason."""
        stamp_path = staged / pkg_build.STAMP_NAME

        # 1. No stamp at all.
        stamp = json.loads(stamp_path.read_text(encoding="utf-8"))
        stamp_path.unlink()
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "no " in reason and pkg_build.STAMP_NAME in reason

        # 2. A stamp the CI tier wrote. It can never authorize a publish: that
        #    tier runs rows 1-6 and 5b and deliberately writes no stamp at all,
        #    so a `tier: ci` stamp means someone made one by hand.
        stamp_path.write_text(
            json.dumps({**stamp, "tier": "ci"}), encoding="utf-8"
        )
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "tier=" in reason and "ci" in reason

        # 3. A schema-1 stamp: the digest-only shape written before the gate
        #    read any evidence.
        legacy = {key: stamp[key] for key in ("tier", "digest", "version", "stamped_at")}
        stamp_path.write_text(json.dumps(legacy), encoding="utf-8")
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "digest-only" in reason

        # 4. A partial stamp: a row it does not record as passed.
        partial = {row: "pass" for row in stamp["rows"] if row != "8"}
        stamp_path.write_text(json.dumps({**stamp, "rows": partial}), encoding="utf-8")
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "rows 8" in reason

        # 5. A digest that differs from a fresh build — an edit landed after the
        #    gate ran. Keyed on the staged CONTENT, not on a git tree hash, which
        #    would miss both the generated files and an uncommitted edit.
        stamp_path.write_text(
            json.dumps({**stamp, "digest": "0" * 64}), encoding="utf-8"
        )
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "changed since the gate ran" in reason

        # 6. A version that differs from the manifest's.
        stamp_path.write_text(
            json.dumps({**stamp, "version": "99.99.99"}), encoding="utf-8"
        )
        reason = pkg_build.check_stamp(staged, allow_dirty=True)
        assert reason and "99.99.99" in reason

        # And each is a *different* message.
        messages = set()
        for mutation in ({"tier": "ci"}, {"schema": 1}, {"rows": partial},
                         {"digest": "1" * 64}, {"version": "98.0.0"}):
            stamp_path.write_text(
                json.dumps({**stamp, **mutation}), encoding="utf-8"
            )
            messages.add(pkg_build.check_stamp(staged, allow_dirty=True))
        assert len(messages) == 5, "two refusals share a message"

    def test_the_publish_recipe_never_reaches_npm(self):
        """``opencode-publish`` no longer uploads: it refuses, names the workflow
        dispatch (the one guarded path, with provenance) and exits non-zero."""
        recipes = _makefile_recipes(REPO_ROOT / "Makefile")
        body = " ".join(recipes["opencode-publish"])
        assert body, "opencode-publish has no recipe"
        assert not re.search(r"\bnpm\s+publish\b", body) and "--provenance" not in body
        assert "workflow" in body
        assert body.rstrip().endswith("exit 1")

    @pytest.mark.skipif(shutil.which("make") is None or os.name == "nt",
                        reason="needs make and a POSIX shell for the recipe")
    def test_the_publish_recipe_refuses_and_names_the_workflow(self):
        done = subprocess.run(["make", "-s", "opencode-publish"], cwd=REPO_ROOT,
                              capture_output=True, text=True, timeout=60)
        assert done.returncode != 0
        assert "workflow dispatch" in done.stderr
        assert "opencode-publish-first" not in done.stderr, "a removed target is still named"

    def test_the_first_release_target_is_gone(self):
        """The first npm release (0.1.1) is done, and its laptop path with it:
        npm only refuses a second "first" publish, so the target could only
        ever refuse. packaging/opencode/README.md keeps the record's pointer."""
        assert "opencode-publish-first" not in _makefile_recipes(REPO_ROOT / "Makefile")
        assert not (PACKAGE_DIR / "first_release.py").exists()

    def test_the_publish_recipe_never_allows_a_dirty_tree(self):
        """``ALLOW_DIRTY`` is a development convenience and must not reach here.

        A build that ships local state is one nobody can reproduce, and npm makes
        the result immutable the moment it is published — so the publish path
        neither sets nor forwards the opt-in, however it was invoked.
        """
        recipes = _makefile_recipes(REPO_ROOT / "Makefile")
        for line in recipes["opencode-publish"]:
            assert "--allow-dirty" not in line, (
                f"the publish recipe can stage from a dirty tree: {line!r}"
            )

    def test_the_ci_tier_writes_no_stamp(self):
        """A `-ci` run can never authorize a publish, and the guard is that it
        leaves nothing behind to be mistaken for authorization."""
        recipes = _makefile_recipes(REPO_ROOT / "Makefile")
        for line in recipes["opencode-package-check-ci"]:
            assert "--write-stamp" not in line, (
                "the CI tier wrote a stamp; only the full gate may"
            )
        assert any(
            "--write-stamp" in line
            for line in recipes["opencode-package-check"]
        ), "the full gate writes no stamp, so opencode-publish can never proceed"

    def test_the_stamp_is_gitignored(self):
        """It never travels: a stamp from another machine attests to that
        machine's rows."""
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "check-ignore",
             f"packaging/opencode/{pkg_build.STAMP_NAME}"],
            capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, "the publish stamp is not gitignored"


# ===========================================================================
# D2 — the exit-3 options: one retry with the caller's flags, then the human
# ===========================================================================

class TestNeedsHumanOptions:
    """Captured stdout through the real Python-to-JavaScript conversion.

    The fixture text is what D2's Python sites print — built with
    ``cli_common.retry_command`` so the command is a real dispatcher command —
    and the assertions are on the tool-call side: one ``--reaggregate`` tool
    call carrying the caller's flags, the human entry last, no ``--force``
    tool call, and nothing of the sort on exit 1.
    """

    RESULT = {
        "mode": "review-plan", "phase": "review-plan", "state": "needs-human",
        "exit": 3, "artifacts": [], "next": None,
    }
    VALUES = {
        "word": "review-plan", "plan": "/p.md", "question": "", "extraFlags": [],
    }

    @staticmethod
    def _captured():
        retry = cli_common.retry_command(
            "review-plan", "/p.md", "--reaggregate",
            flags=["--host", "opencode", "--quick"],
        )
        return (
            "ERROR: runner refused\n"
            "Refused before dispatch: reason_code=runner_invalid_model\n"
            "Options (nothing was dispatched; every result already on disk is kept):\n"
            "  1. Repair first: the runner's model id is not one its CLI accepts.\n"
            f"  2. Then re-invoke with `{retry}` — it re-dispatches exactly this "
            "batch; --force is not needed and would re-run the reviewer panel.\n"
            "  3. Otherwise report this to the user.\n"
        )

    def test_exit_three_offers_one_reaggregate_call_and_the_human_entry_last(
        self, built_package
    ):
        result = node_json(
            f"""
            const child = {json.dumps({
                "code": 3, "argv": ["uv", "run"], "stdout": "",
                "stderr": self._captured(), "result": self.RESULT,
                "resultRaw": None, "truncated": False, "banner": {},
                "aborted": False, "timedOut": False, "spawnError": None,
            })}
            const out = T.terminalResult(
              child, {{ anchor: "/anchor", surface, values: {json.dumps(self.VALUES)} }},
            )
            emit({{
              options: out.options,
              mechanical: out.options.map((o) => T.isMechanical(o, surface)),
            }})
            """,
            built_package,
        )
        options = result["options"]
        calls = [o for o in options if "tool" in o]
        assert len(calls) == 1, options
        assert calls[0]["args"]["mode"] == "review-plan"
        assert calls[0]["args"]["plan"] == "/p.md"
        # The caller's selector rides along; the baked --host is the tool's own
        # and is stripped by the parser, as every reserved flag is.
        assert calls[0]["args"]["extra_flags"] == ["--quick", "--reaggregate"]
        assert not any("--force" in o.get("args", {}).get("extra_flags", [])
                       for o in calls)
        assert options[-1] == {"human": mode_table.NEEDS_HUMAN_OPTION}
        assert set(options[-1]) == {"human"}
        # The retry is the surface's mechanical continuation; the human entry
        # never is, so the continuation loop cannot auto-follow it.
        assert result["mechanical"][-1] is False
        assert result["mechanical"][0] is True

    def test_exit_one_carries_no_human_entry(self, built_package):
        for stderr, expect_options in ((self._captured(), True), ("", False)):
            result = node_json(
                f"""
                const child = {json.dumps({
                    "code": 1, "argv": ["uv", "run"], "stdout": "",
                    "stderr": stderr, "result": None, "resultRaw": None,
                    "truncated": False, "banner": {}, "aborted": False,
                    "timedOut": False, "spawnError": None,
                })}
                emit(T.terminalResult(
                  child, {{ anchor: "/anchor", surface, values: {json.dumps(self.VALUES)} }},
                ))
                """,
                built_package,
            )
            assert result["state"] == "error"
            if expect_options:
                assert all("tool" in o for o in result["options"])
                assert not any("human" in o and "tool" not in o for o in result["options"])
            else:
                assert "options" not in result

    def test_status_stdout_yields_no_option_missing_the_flags(
        self, built_package, tmp_path, capsys
    ):
        """The JS half of the printed-text carrier: ``toolCallsFor`` over a real
        ``status`` stdout (log tail inlined) has no ``--reaggregate`` option
        without ``--quick``."""
        from utils import detach, run_status, status_file

        plan = tmp_path / "p.md"
        plan.write_text("# p\n", encoding="utf-8")
        phase = tmp_path / "p" / "review-plan"
        phase.mkdir(parents=True)
        line = cli_common.retry_command(
            "review-plan", str(plan), "--reaggregate", flags=["--quick"]
        )
        Path(detach.log_path(str(phase))).write_text(
            f"Re-invoke to retry only the failures:\n  {line}\n", encoding="utf-8"
        )
        status_file.claim_run(str(phase), {
            "run_id": "run-js-000001", "state": "failed", "exit_code": 3,
            "error": "BatchFailed", "log_path": detach.log_path(str(phase)),
            "detached": True, "mode": "review-plan", "replay_flags": ["--quick"],
        })
        assert run_status.main(["--plan-file", str(plan), "--view", "run"]) == 3
        stdout = capsys.readouterr().out
        result = node_json(
            f"""
            const child = {json.dumps({
                "code": 3, "argv": ["uv", "run"], "stdout": stdout,
                "stderr": "", "result": None, "resultRaw": None,
                "truncated": False, "banner": {}, "aborted": False,
                "timedOut": False, "spawnError": None,
            })}
            emit(T.terminalResult(
              child, {{ anchor: "/anchor", surface, values: {json.dumps(self.VALUES)} }},
            ).options)
            """,
            built_package,
        )
        calls = [o for o in result if "tool" in o]
        reaggregates = [o for o in calls if "--reaggregate" in o["args"]["extra_flags"]]
        assert reaggregates, result
        assert all("--quick" in o["args"]["extra_flags"] for o in reaggregates)
        assert result[-1] == {"human": mode_table.NEEDS_HUMAN_OPTION}


class TestTheToolResultCarriesTheValidationCounts:
    """§6 T6.1, end to end on a detached run: the worker's checkpoint →
    `.status.json` → `classify_run`'s view → `run_status`'s result line → the
    tool result the opencode host receives. Run b38de8bb's summary left out
    its 3 needs-human-decision groups because no hop carried the counts."""

    VALUES = {
        "word": "review-plan", "plan": "/p.md", "question": "", "extraFlags": [],
    }

    def test_a_finished_detached_run_hands_the_host_its_counts(
        self, built_package, tmp_path, capsys
    ):
        from utils import review_orchestrator_base as rob
        from utils import status_file

        plan = tmp_path / "p.md"
        plan.write_text("# p\n", encoding="utf-8")
        phase = tmp_path / "p" / "review-plan"
        phase.mkdir(parents=True)
        status_file.write_status(str(phase), {
            "phase": "review-plan", "state": "complete",
        })
        # The worker claims the dir first, then its report records the counts.
        status_file.claim_run(str(phase), {
            "run_id": "run-counts-js-01", "state": "done", "exit_code": 0,
            "detached": True, "mode": "review-plan",
        })
        groups = (
            [{"validation_status": "valid"}] * 53
            + [{"validation_status": "invalid"}]
            + [{"validation_status": "needs-human-decision"}] * 3
        )
        # The worker's own write, through the one recorder.
        counts = rob.record_validation_counts(str(phase), groups)
        assert counts == {
            "valid": 53, "invalid": 1,
            "needs_human_decision": 3, "validation_failed": 0,
        }

        ctx = cli_common.activate_result(cli_common.ResultContext())
        try:
            # Pinned by run id, as the plugin's supervised poll pins it: an
            # unselected listing carries no single run's counts.
            assert run_status.main([
                "--plan-file", str(plan), "--view", "run",
                "--run-id", "run-counts-js-01",
            ]) == 0
            poll_line = ctx.payload(0)
        finally:
            cli_common.deactivate_result()
        stdout = capsys.readouterr().out
        assert poll_line["validation_counts"] == counts

        result = node_json(
            f"""
            const child = {json.dumps({
                "code": 0, "argv": ["uv", "run"], "stdout": stdout,
                "stderr": "", "result": poll_line, "resultRaw": None,
                "truncated": False, "banner": {}, "aborted": False,
                "timedOut": False, "spawnError": None,
            })}
            emit(T.terminalResult(
              child, {{ anchor: "/anchor", surface, values: {json.dumps(self.VALUES)} }},
            ))
            """,
            built_package,
        )
        assert result["result"]["validation_counts"] == counts


# ===========================================================================
# Permission
# ===========================================================================

class TestPermission:
    """OpenCode applies a ``deny`` rule itself, by not offering the tool, and
    leaves an ``ask`` rule to the plugin (measured on 2.6.7)."""

    def _call(self, package, uv_stub, assert_js):
        log = uv_stub.log_path
        script = log.parent / "permission.json"
        script.write_text(json.dumps([_DONE]), encoding="utf-8")
        log.write_text("", encoding="utf-8")
        got = node_json(
            f"""
            const host = opencode()
            const asked = host.ctx.permission.assert
            host.ctx.permission.assert = async (input) => {{
              await asked(input)
              await ({assert_js})()
            }}
            const cleanup = await plugin.setup(host.ctx)
            const r = await host.seen.tools[0].execute(
              {{ mode: "init", plan: "", extra_flags: [] }}, toolContext({{ agent: "plan" }}))
            cleanup()
            emit({{ result: JSON.parse(r.content), asked: host.seen.asserted }})
            """,
            package,
            env={**uv_stub.env, "STUB_LOG": str(log), "STUB_SCRIPT_FILE": str(script)},
        )
        return got["result"], got["asked"], log.read_text(encoding="utf-8")

    def test_it_is_asked_once_for_the_calling_agent_and_session(
        self, built_package, uv_stub
    ):
        result, asked, spawned = self._call(built_package, uv_stub, "async () => {}")
        assert result["ok"] is True and spawned
        assert asked == [{
            "sessionID": "ses_1", "agent": "plan", "action": mode_table.TOOL_NAME,
            "resources": ["*"], "save": ["*"],
            "metadata": {"mode": "init", "plan": "", "question": "", "extra_flags": []},
            "source": {"type": "tool", "messageID": "msg_1", "id": "call_1"},
        }]

    @pytest.mark.parametrize("said, reads", [
        ("This run cannot ask the user.", "This run cannot ask the user."),
        # `Permission.DeclinedError`, a plain "no", carries no message.
        ("", "The user declined it."),
    ])
    def test_a_refusal_runs_nothing_and_says_so(
        self, built_package, uv_stub, said, reads
    ):
        result, _, spawned = self._call(
            built_package, uv_stub,
            f"async () => {{ throw new Error({json.dumps(said)}) }}")
        assert spawned == "", "a child was spawned"
        assert result["ok"] is False and result["state"] == "needs-human"
        assert "nothing was run" in result["message"] and reads in result["message"]

    def test_a_call_that_cannot_ask_runs_nothing(self, built_package, uv_stub):
        result = node_json(
            f"""
            emit(await plugin.execute({json.dumps(RELAY_ARGS)},
              calling({json.dumps(str(uv_stub.log_path.parent))},
                {{ authorize: undefined }}), surface))
            """,
            built_package, env=uv_stub.env,
        )
        assert result["ok"] is False and "nothing was run" in result["message"]
        assert not uv_stub.log_path.exists()


# ===========================================================================
# The session's directory and model
# ===========================================================================

#: `ctx.session.get`'s and `ctx.session.context`'s own shapes on 2.6.7.
_MODEL = {"providerID": "opencode", "id": "nemotron-3-ultra-free"}


def _facts(package: Path, session, messages=(), *, location=None, budget=""):
    """``sessionFacts`` for a session record and its messages, as JS or JSON."""
    get = session if isinstance(session, str) else f"async () => ({json.dumps(session)})"
    return node_json(
        f"""
        const host = opencode({{
          location: {json.dumps(location or {})},
          session: {{ get: {get}, context: async () => ({json.dumps(list(messages))}) }},
        }})
        emit(await T.sessionFacts(host.ctx, toolContext(), surface{budget}))
        """,
        package,
    )


class TestTheSessionIsObservedAndHandedToPython:
    """The plugin observes; the ladder decides (D3o).

    THE DEFECT. A `--review-plan --quick` run launched from a TUI session whose
    model was `opencode/nemotron-3-ultra-free` validated all sixteen of its
    batches on `opencode/big-pickle` — the host's credential-free *floor*, which
    is what `resolve_subagent_runner` falls to when no layer has an opinion. A
    tool's context carries no model, so the plugin asks the session and exports
    the answer, and Python's ladder decides what it means.
    """

    def test_the_surface_carries_the_env_name_from_its_python_owner(self):
        """The name is generated, like every flag and mode word (rule 2)."""
        surface = pkg_build.cli_surface()
        assert (
            surface["dispatcher"]["session_model_env"]
            == provider_registry.HOST_SESSION_MODEL_ENV
        )

    def test_the_env_name_is_not_a_js_literal(self):
        """A second spelling is a second owner, which is the rule this breaks."""
        body = _code_only(SRC_MJS.read_text(encoding="utf-8"))
        assert provider_registry.HOST_SESSION_MODEL_ENV not in body

    def test_the_efforts_are_the_adapters_own(self):
        """A variant is passed on as `:<effort>` only when the adapter splits it
        back off, so the list is generated from that adapter's own."""
        from utils.providers import opencode as adapter
        from utils.providers.reasoning import split_reasoning_effort

        efforts = pkg_build.cli_surface()["dispatcher"]["session_model_efforts"]
        assert set(efforts) == set(adapter.REASONING_EFFORTS)
        assert "default" not in efforts
        for effort in efforts:
            assert split_reasoning_effort(f"p/m:{effort}", adapter.REASONING_EFFORTS) == (
                "p/m", effort)
        body = _code_only(SRC_MJS.read_text(encoding="utf-8"))
        assert not [effort for effort in efforts if f'"{effort}"' in body]

    def test_the_sessions_own_model_and_directory(self, built_package, tmp_path):
        here = str(tmp_path / "repo" / "sub")
        found = _facts(
            built_package, {"model": _MODEL, "location": {"directory": here}},
            [{"id": "msg_1", "type": "assistant",
              "model": {"providerID": "x", "id": "y"}}],
            location={"directory": here, "project": {"directory": str(tmp_path / "repo")}},
        )
        assert found == {"anchor": str(tmp_path / "repo"),
                         "model": "opencode/nemotron-3-ultra-free"}

    def test_a_session_on_the_default_model_is_read_off_the_calls_message(
        self, built_package
    ):
        """``session.model`` is absent until something selects one (measured on
        2.6.7), and the message this very call belongs to names what made it."""
        messages = [
            {"id": "msg_0", "type": "assistant", "model": {"providerID": "old", "id": "m"}},
            {"id": "msg_u", "type": "user"},
            {"id": "msg_1", "type": "assistant", "model": dict(_MODEL, variant="low")},
        ]
        assert _facts(built_package, {"location": {}}, messages)["model"] == (
            "opencode/nemotron-3-ultra-free:low")
        assert _facts(built_package, {"location": {}}, messages[:2])["model"] is None

    @pytest.mark.parametrize("variant, suffix", [
        ("low", ":low"),
        ("max", ":max"),
        # OpenCode's word for no choice.
        ("default", ""),
        ("", ""),
        (None, ""),
        (7, ""),
        # Words the adapter would leave on the model id.
        ("thinking", ""),
        ("low:high", ""),
        ("open/router", ""),
        ("two words", ""),
    ])
    def test_only_an_effort_the_adapter_splits_back_off_rides_along(
        self, built_package, variant, suffix
    ):
        model = {"providerID": "openrouter", "id": "~deepseek/deepseek-flash-latest",
                 "variant": variant}
        assert _facts(built_package, {"model": model})["model"] == (
            "openrouter/~deepseek/deepseek-flash-latest" + suffix)

    @pytest.mark.parametrize("session", [
        {}, {"model": {"providerID": "opencode"}}, {"model": {"id": "x"}},
        {"model": {"providerID": " ", "id": "x"}}, None,
    ])
    def test_a_session_that_cannot_answer_yields_null(self, built_package, session):
        """Null means "the host did not say", which Python reads as no rung."""
        assert _facts(built_package, session)["model"] is None

    def test_a_failed_lookup_falls_back_to_the_instance_location(
        self, built_package, tmp_path
    ):
        here = str(tmp_path / "repo")
        location = {"directory": here, "project": {"directory": here}}
        for get in ("async () => { throw new Error('gone') }", "undefined"):
            assert _facts(built_package, get, location=location) == {
                "anchor": here, "model": None}

    def test_a_hanging_host_costs_the_budget_and_no_more(self, built_package, tmp_path):
        """The budget holds against a host that ignores an ``AbortSignal``, and
        what was answered before it ran out is kept."""
        here = str(tmp_path)
        started = time.monotonic()
        assert _facts(
            built_package, "() => new Promise(() => {})", budget=", 250",
            location={"directory": here, "project": {"directory": here}},
        ) == {"anchor": here, "model": None}
        # Generous: this bounds a runaway wait, not node's startup.
        assert time.monotonic() - started < 60

    @staticmethod
    def _call(directory: Path, session: dict) -> str:
        """JS: one ``init`` through the registered tool, for *session*."""
        return f"""
            const host = opencode()
            host.ctx.session.get = async () => ({json.dumps(
                {**session, "location": {"directory": str(directory)}})})
            const cleanup = await plugin.setup(host.ctx)
            const r = await host.seen.tools[0].execute(
              {{mode: "init", plan: "", question: "", extra_flags: []}}, toolContext())
            cleanup()
            emit(JSON.parse(r.content))
        """

    def test_the_model_reaches_the_child_and_the_result(
        self, built_package, tmp_path
    ):
        """End to end: the model reaches the child's environment and the result.

        The whole point of reading it at all. The dispatcher's own environment is
        what the detached worker inherits (`utils/detach.py`'s `child_env` copies
        `os.environ`), so setting it on the launcher sets it for every poll and
        for the fan-out itself.
        """
        env_log = tmp_path / "child-env.json"
        stub, launch_env = spawnable_stub(
            tmp_path, "uv-env-stub",
            "#!/usr/bin/env python3\n"
            "import json, os\n"
            f"open({json.dumps(str(env_log))}, 'w', encoding='utf-8').write(\n"
            "    json.dumps({k: v for k, v in os.environ.items()\n"
            "                if k.startswith('MULTI_LLM_')}))\n"
            'print(\'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}\')\n',
        )
        outcome = node_json(
            f"""
            {self._call(tmp_path, {"model": _MODEL})}
            """,
            built_package,
            env={"MULTI_LLM_UV": str(stub), **launch_env,
                 provider_registry.HOST_SESSION_MODEL_ENV: "another/sessions-model"},
        )
        assert outcome["session_model"] == "opencode/nemotron-3-ultra-free"
        child_env = json.loads(env_log.read_text(encoding="utf-8"))
        assert child_env[provider_registry.HOST_SESSION_MODEL_ENV] == (
            "opencode/nemotron-3-ultra-free"
        )

    def test_a_session_with_no_model_leaves_the_variable_unset(
        self, built_package, tmp_path
    ):
        """Unset, never empty, and never the one the server was started with,
        which is another session's.

        Python treats blank as "the host did not say", but only because this side
        never writes one — the two halves agree by construction rather than by a
        special case on each side.
        """
        env_log = tmp_path / "child-env-2.json"
        stub, launch_env = spawnable_stub(
            tmp_path, "uv-env-stub-2",
            "#!/usr/bin/env python3\n"
            "import json, os\n"
            f"open({json.dumps(str(env_log))}, 'w', encoding='utf-8').write(\n"
            "    json.dumps({k: v for k, v in os.environ.items()\n"
            "                if k.startswith('MULTI_LLM_')}))\n"
            'print(\'MULTI_LLM_RESULT: {"state":"done","exit":0,"next":null}\')\n',
        )
        outcome = node_json(
            f"""
            {self._call(tmp_path, {})}
            """,
            built_package,
            env={"MULTI_LLM_UV": str(stub), **launch_env,
                 provider_registry.HOST_SESSION_MODEL_ENV: "another/sessions-model"},
        )
        assert "session_model" not in outcome
        child_env = json.loads(env_log.read_text(encoding="utf-8"))
        assert provider_registry.HOST_SESSION_MODEL_ENV not in child_env


# ===========================================================================
# The route signal and the lifted next step (plans/next-phase-command.md T2, T8)
# ===========================================================================

#: Schema v5's route signal, from the generated surface (never retyped).
ROUTE_ENV = pkg_build.cli_surface()["dispatcher"]["route_env"]

#: Every next-phase spelling the capability data carries, read through the
#: accessor: six ``(host, route)`` cells.
NEXT_COMMAND_CELLS = [
    (host_id, route)
    for host_id in caps.host_ids()
    for route in caps.next_command_routes(host_id)
]

NEXT_STEP_ARGS = {"mode": "review-plan", "plan": "p.md", "question": "",
                  "extra_flags": []}
NEXT_STEP_VALUES = {"word": "review-plan", "plan": "/w/p.md", "question": "",
                    "extraFlags": []}
NEXT_STEP_LAUNCH = {
    "exit": 0,
    "stdout": [
        "run_id: RID-N",
        "log: /tmp/next.log",
        'MULTI_LLM_RESULT: {"mode":"review-plan","state":"done","exit":0,'
        '"artifacts":[],"next":null}',
    ],
}


def _next_step(command=None, *, complete=False):
    """A ``user_next_step`` value shaped like the dispatcher's (§2.1)."""
    if complete:
        return {"phase": None, "command": None, "complete": True}
    return {
        "phase": "implement",
        "command": command,
        "optional_before": [{
            "phase": "review-tasks",
            "command": "/multi-llm --review-tasks /w/p.md",
            "why": next(
                m for m in mode_table.MODES if m.name == "review-tasks"
            ).optional_why,
        }],
        "complete": False,
    }


def _child(code, state, **payload):
    """A synthetic finished child for ``terminalResult``."""
    body = {"mode": "status", "state": state, "exit": code, "artifacts": [],
            "next": None, **payload}
    return {
        "code": code,
        "result": body,
        "stdout": f"{cli_common.RESULT_MARKER} {json.dumps(body)}\n",
    }


class TestTheRouteSignalReachesEveryChild:
    def test_the_surface_carries_the_owners_name_and_this_hosts_route(self):
        assert ROUTE_ENV == {"name": mode_table.ROUTE_ENV, "value": "package"}
        assert ROUTE_ENV["value"] in mode_table.TOOL_ROUTES
        assert ROUTE_ENV["value"] in caps.next_command_routes("opencode")

    def test_neither_the_name_nor_the_value_is_a_js_literal(self):
        """The plugin reads both strings from the surface (T2)."""
        body = _code_only(SRC_MJS.read_text(encoding="utf-8"))
        assert ROUTE_ENV["name"] not in body
        for quote in ('"', "'", "`"):
            assert f"{quote}{ROUTE_ENV['value']}{quote}" not in body

    def test_the_launch_and_every_poll_carry_it(
        self, built_package, uv_stub, tmp_path
    ):
        env_log = tmp_path / "child-env.log"
        result, calls = uv_stub.run(
            built_package, NEXT_STEP_ARGS,
            [NEXT_STEP_LAUNCH, _poll(2), _poll(0, state="done")],
            extra_env={"STUB_ENV_LOG": str(env_log)},
        )
        envs = [json.loads(line) for line in
                env_log.read_text(encoding="utf-8").splitlines() if line]
        assert len(calls) == 3 and len(envs) == 3, (calls, envs)
        assert [env.get(ROUTE_ENV["name"]) for env in envs] == (
            [ROUTE_ENV["value"]] * 3
        )
        assert result["ok"] is True

    @pytest.mark.parametrize("spelling", [
        "previous-version", "no-route-env", "empty-route-name", "no-route-value",
    ])
    def test_a_stale_surface_is_refused_and_spawns_nothing(
        self, tmp_path, uv_stub, spelling
    ):
        """A v4 surface, or a v5 one without a usable ``dispatcher.route_env``,
        is refused like a version mismatch: no tool registered, a warning naming
        the repair, and ``execute`` (reached directly) spawns no child. Never a
        spawn without the route signal, which would print the file-shim
        spelling on this route."""
        current = pkg_build.cli_surface()
        dispatcher = dict(current["dispatcher"])
        if spelling == "previous-version":
            dispatcher.pop("route_env")
            stale = dict(
                current, schema_version=pkg_build.SURFACE_SCHEMA_VERSION - 1,
                dispatcher=dispatcher,
                modes=[{k: v for k, v in row.items() if k != "optional_why"}
                       for row in current["modes"]],
            )
        else:
            if spelling == "no-route-env":
                dispatcher.pop("route_env")
            elif spelling == "empty-route-name":
                dispatcher["route_env"] = dict(ROUTE_ENV, name="")
            else:
                dispatcher["route_env"] = {"name": ROUTE_ENV["name"]}
            stale = dict(current, dispatcher=dispatcher)
        package = tmp_path / "stale"
        (package / "dist").mkdir(parents=True)
        shutil.copy2(SRC_MJS, package / "dist" / "index.mjs")
        (package / "dist" / "cli-surface.json").write_text(
            json.dumps(stale), encoding="utf-8")
        log = tmp_path / "spawns.log"
        log.write_text("", encoding="utf-8")
        script = tmp_path / "script.json"
        script.write_text(json.dumps([_poll(0, state="done")]), encoding="utf-8")
        result = run_node(
            f"""
            const {{ default: plugin }} = await import({json.dumps(module_url(package))})
            {HARNESS_JS}
            const host = opencode()
            const cleanup = await plugin.setup(host.ctx)
            const surface = plugin.__testing.loadSurface()
            const answer = await plugin.execute(
              {json.dumps(NEXT_STEP_ARGS)}, calling({json.dumps(str(tmp_path))}),
              surface,
            )
            cleanup()
            console.log("@@" + JSON.stringify({{
              tools: host.seen.tools, surface, answer,
            }}) + "@@")
            """,
            env={**uv_stub.env, "STUB_LOG": str(log),
                 "STUB_SCRIPT_FILE": str(script)},
        )
        assert result.returncode == 0, result.stderr
        payload_json = json.loads(re.search(r"@@(.*)@@", result.stdout, re.S).group(1))
        assert payload_json["tools"] == [], "the tool registered on a stale surface"
        assert payload_json["surface"] is None
        assert payload_json["answer"]["ok"] is False
        assert log.read_text(encoding="utf-8") == "", "a child was spawned"
        assert "[multi-llm]" in result.stderr and "reinstall" in result.stderr
        if spelling != "previous-version":
            assert "route_env" in result.stderr


class TestTheNextStepIsLiftedAndNeverFollowed:
    """§2.4 on this route: ``terminalResult`` lifts, ``isMechanical`` ignores."""

    def test_exit_0_moves_it_out_of_the_payload(self, built_package):
        """Fix round 26 (live run 11, the decline run printed "Workflow
        complete." twice): moved, not copied, so the section the model
        copies is in the result once."""
        step = _next_step("/multi-llm --implement /w/p.md")
        out = _terminal(built_package, _child(0, "done", user_next_step=step),
                        NEXT_STEP_VALUES)
        assert out["ok"] is True
        assert out["user_next_step"] == step
        assert "user_next_step" not in out["result"]
        assert "next_phase" not in json.dumps(out)

    def test_the_completed_form_is_lifted_too(self, built_package):
        step = _next_step(complete=True)
        out = _terminal(built_package, _child(0, "done", user_next_step=step),
                        NEXT_STEP_VALUES)
        assert out["user_next_step"] == {
            "phase": None, "command": None, "complete": True}

    def test_exit_2_of_a_phase_already_complete_lifts_it(self, built_package):
        step = _next_step("/multi-llm --generate-tasks /w/p.md")
        out = _terminal(
            built_package,
            _child(2, cli_common._STATE_BY_EXIT[cli_common.EXIT_NOTHING_TO_DO],
                   mode="review-plan", user_next_step=step),
            NEXT_STEP_VALUES,
        )
        assert out["ok"] is True and out["exit"] == 2
        assert out["user_next_step"] == step
        assert "next_phase" not in json.dumps(out)

    def test_a_still_running_poll_carries_none(self, built_package):
        out = _terminal(built_package, _child(2, cli_common.STATE_RUNNING),
                        NEXT_STEP_VALUES)
        assert "user_next_step" not in out
        assert "user_next_step" not in out["result"]

    def test_an_absent_key_lifts_nothing(self, built_package):
        out = _terminal(built_package, _child(0, "done"), NEXT_STEP_VALUES)
        assert "user_next_step" not in out

    @pytest.mark.parametrize("code", [1, 3])
    def test_exit_1_and_3_lift_nothing(self, built_package, code):
        step = _next_step("/multi-llm --implement /w/p.md")
        out = _terminal(built_package, _child(code, "error", user_next_step=step),
                        NEXT_STEP_VALUES)
        assert "user_next_step" not in out

    def test_redaction_leaves_every_spelling_intact(self, built_package):
        """All six ``next_command`` spellings survive ``redactCommand`` and the
        lift byte for byte: they are the host's own invocation, never a
        ``uv run`` line."""
        commands = [
            caps.next_command_template(host_id, route).replace(
                "{args}", "--generate-tasks /w/plans/p.md")
            for host_id, route in NEXT_COMMAND_CELLS
        ]
        assert len(commands) == 6
        children = []
        for command in commands:
            child = _child(0, "done", user_next_step=_next_step(command))
            child["stdout"] = (f"re-run it with: {command}\n[NEXT_COMMAND] {command}\n"
                               + child["stdout"])
            children.append({
                "code": 0, "argv": ["uv", "run"], "stderr": "", "resultRaw": None,
                "truncated": False, "banner": {}, "aborted": False,
                "timedOut": False, "spawnError": None, **child,
            })
        out = node_json(
            f"""
            const commands = {json.dumps(commands)}
            const children = {json.dumps(children)}
            emit({{
              redacted: commands.map((c) => T.redactCommand(c, null, surface)),
              lifted: children.map((child) => T.terminalResult(
                child, {{ anchor: "/anchor", surface,
                          values: {json.dumps(NEXT_STEP_VALUES)} }},
              )),
            }})
            """,
            built_package,
        )
        assert out["redacted"] == commands
        for command, result in zip(commands, out["lifted"]):
            assert result["user_next_step"]["command"] == command
            assert "user_next_step" not in result["result"]
            lines = result["output"].split("\n")
            assert f"re-run it with: {command}" in lines
            # Fix round 27: the block line the lifted step carries is left to it.
            assert f"[NEXT_COMMAND] {command}" not in lines


class TestTheOutputLeavesTheBlockToTheStep:
    """The Fable review of fix round 26 (relay #1): the block printed after
    a terminal poll's text handed the model the manual note and the optional
    whys in `output` beside `user_next_step.markdown`. A result that carries
    the step leaves the block's lines to it; the text above stays."""

    MARKERS = tuple(pkg_build.cli_surface()["dispatcher"]["next_step_markers"])

    def _carried(self, output):
        return [line for line in (output or "").split("\n")
                if any(line == marker or line.startswith(marker + " ")
                       for marker in self.MARKERS)]

    def _real(self, argv, monkeypatch, capsys):
        """The dispatcher's own stdout and result for *argv*, on this route."""
        import multi_llm
        from utils import detach as _detach

        for name in ("MULTI_LLM_HOST", _detach.PLAN_ARG_ENV, _detach.WORKER_ENV):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setenv(ROUTE_ENV["name"], ROUTE_ENV["value"])
        capsys.readouterr()
        code = multi_llm.main(list(argv))
        out = capsys.readouterr().out
        assert code == 0, out
        return {"code": 0, "stdout": out,
                "result": cli_common.parse_result_line(out)}

    def test_the_markers_are_the_ones_the_step_carries(self):
        from utils import next_phase as _np

        assert set(self.MARKERS) == set(_np.CARRIED_BLOCK_MARKERS)
        assert _np.RUNNER_WARNING_MARKER not in self.MARKERS

    def test_a_real_complete_poll_says_the_manual_note_once(
        self, built_package, tmp_path, monkeypatch, capsys,
    ):
        from tests.support.manual_tasks import _complete_plan
        from tests.support.next_command_world import _terminal_record

        plan = _complete_plan(tmp_path / "project")
        _terminal_record(plan, "apply-fixes", mode="apply-code-fixes",
                         plan_file=str(plan))
        child = self._real(["status", str(plan), "--view", "run", "--phase",
                            "apply-code-fixes", "--host", "opencode"], monkeypatch, capsys)
        assert "[MANUAL_TASK_NOTE] " in child["stdout"]
        out = _terminal(built_package, child, dict(NEXT_STEP_VALUES, plan=str(plan)))
        step = out["user_next_step"]
        assert step["complete"] is True and step["manual_tasks"]
        assert self._carried(out["output"]) == [], out["output"]
        assert step["manual_tasks_note"] not in out["output"]
        assert "runs ({phase}/.status.json)" in out["output"]

    def test_a_real_poll_says_the_optional_why_once(
        self, built_package, tmp_path, monkeypatch, capsys,
    ):
        from tests.support.next_command_world import _terminal_record, build
        from tests.support.next_phase_world import P, S, UP_TO_TASKS, WHY_REVIEW_TASKS

        root = tmp_path / "project"
        root.mkdir()
        monkeypatch.chdir(root)
        plan = build(root, S(UP_TO_TASKS))
        _terminal_record(plan, "generate-tasks", mode="generate-tasks",
                         plan_file=str(plan), plan_arg=P)
        child = self._real(["status", P, "--view", "run", "--phase",
                            "generate-tasks", "--host", "opencode"], monkeypatch, capsys)
        assert "[NEXT_COMMAND_OPTIONAL_WHY] " + WHY_REVIEW_TASKS in child["stdout"]
        out = _terminal(built_package, child, dict(NEXT_STEP_VALUES, plan=str(plan)))
        assert out["user_next_step"]["optional_before"][0]["why"] == WHY_REVIEW_TASKS
        assert self._carried(out["output"]) == [], out["output"]
        assert WHY_REVIEW_TASKS not in out["output"]

    def test_an_exit_2_rerun_leaves_it_too(self, built_package):
        step = _next_step("/multi-llm --implement /w/p.md")
        child = _child(2, "nothing-to-do", user_next_step=step)
        child["stdout"] = ("review-plan is already complete for this plan.\n"
                           f"[NEXT_COMMAND] {step['command']}\n" + child["stdout"])
        out = _terminal(built_package, child, NEXT_STEP_VALUES)
        assert out["user_next_step"] == step
        assert out["output"] == "review-plan is already complete for this plan."

    def test_a_result_without_the_step_keeps_every_line(self, built_package):
        child = _child(0, "done")
        child["stdout"] = ("[WORKFLOW_COMPLETE]\n[MANUAL_TASK] T011 Manual playthrough\n"
                           + child["stdout"])
        out = _terminal(built_package, child, NEXT_STEP_VALUES)
        assert "user_next_step" not in out
        assert out["output"].split("\n") == [
            "[WORKFLOW_COMPLETE]", "[MANUAL_TASK] T011 Manual playthrough"]

    def test_what_the_step_does_not_carry_stays(self, built_package):
        step = _next_step("/multi-llm --implement /w/p.md")
        child = _child(0, "done", user_next_step=step)
        kept = [
            "[RUNNER_WARNING] implement on this host is refused: say so first",
            "  [NEXT_COMMAND] an indented quote is not the block",
            "[NEXT_COMMAND]x not a marker line either",
        ]
        child["stdout"] = "\n".join(
            kept[:1] + [f"[NEXT_COMMAND] {step['command']}"] + kept[1:]
        ) + "\n" + child["stdout"]
        out = _terminal(built_package, child, NEXT_STEP_VALUES)
        assert out["output"].split("\n") == kept

    def test_the_continuation_loop_never_follows_it(self, built_package, uv_stub):
        """Zero follows for a result carrying only ``user_next_step`` — even one
        whose command carries a mechanical-continuation flag."""
        marker = pkg_build.cli_surface()["dispatcher"]["mechanical_continuations"][0]
        step = _next_step("/multi-llm --review-plan /w/p.md " + marker)
        result, calls = uv_stub.run(
            built_package, NEXT_STEP_ARGS,
            [NEXT_STEP_LAUNCH, _poll(0, state="done", user_next_step=step),
             NEXT_STEP_LAUNCH],
        )
        assert len(calls) == 2, calls
        assert "continuations" not in result
        assert result["user_next_step"] == step
        assert result.get("next") is None
