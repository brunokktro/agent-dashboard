"""catalog_repin - pin the agent-dashboard entry of the official App Store catalog.

Every release moves `source.ref` of the `agent-dashboard` entry in
``kirodotdev/KiroCrewApps:catalog/official-registry.json`` to the NEW release
commit, through exactly one pull request from the contributor fork. This module
is the whole procedure; ``bin/catalog-repin`` is its CLI and ``bin/make-release``
calls :func:`repin` after the release verification reports ``ALL MATCH``.

Design, in the order the code runs:

* **GitHub REST/Git Data API only.** No clone, no ``git push``. The fork branch
  is built from the CURRENT upstream ``main`` (commit + tree), never from the
  fork's ``main``, which can be far behind. Forks share the object network, so
  the fork can parent a commit on an upstream commit.
* **Dedup before any write.** Every open and closed PR is enumerated, matched by
  exact head branch and broadly by ``agent-dashboard`` in title/body, and the ref
  each one pins is read from its head commit. Same ref already on main or in a
  merged PR: no-op. Open PR with the same ref: no-op, print its URL. Open PR for
  the same version with another ref: update its branch (the PR follows). Open PR
  for another version: left untouched, a new version branch is opened.
* **Formatting is reproduced, never executed.** Upstream ``tools/format.py`` is
  ``json.dumps(obj, indent=2) + "\\n"``; this module applies the same transform
  and refuses an upstream file that is not already in that form, so the diff is
  exactly one line. Downloaded scripts are never run.
* **Verified after writing.** The branch must point at our commit, the file on
  the branch must have our blob SHA and bytes, and the PR head must equal our
  commit.

The transport is injected, so the whole decision table is tested offline.
"""

from __future__ import annotations

import base64
import difflib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

UPSTREAM = "kirodotdev/KiroCrewApps"
FORK = "brunokktro/KiroCrewApps"
APP_REPO = "brunokktro/agent-dashboard"
APP_NAME = "agent-dashboard"
REGISTRY_PATH = "catalog/official-registry.json"
BASE_BRANCH = "main"
SECRETS_ENV = Path.home() / ".kiro/secrets/github.env"
SCANNER = Path(__file__).resolve().parent / "scan-release"

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$")
# Public repository: nothing that names the internal toolchain or company
# systems goes into a title, body or commit message. The terms are assembled
# from fragments, the same way bin/scan-release keeps its markers, so this
# public file does not spell them out.
_TERM_PARTS = (
    ("ama", "zon"), ("am", "zn"), ("mid", "way"), ("tool", "box"), ("isen", "gard"),
    ("kirocrew", "_ama", "zon"), ("mcs", "cli"), ("a2", "z\\.com"), ("co", "rp\\b"),
    ("inter", "nal"), ("sla", "ck"), ("qu", "ip"), ("sim ", "ticket"),
)
INTERNAL_TERMS = re.compile(
    "|".join("".join(parts) for parts in _TERM_PARTS) + r"|\bP5\d{8}\b|\bCR-\d+",
    re.I,
)


class CatalogError(Exception):
    """A catalog step failed; the message says what and what to do."""


class ApiError(CatalogError):
    def __init__(self, status: int, method: str, path: str, detail: str = "") -> None:
        super().__init__(f"HTTP {status} on {method} {path}: {detail[:300]}")
        self.status = status


class Transport(Protocol):
    def __call__(self, method: str, path: str, body: dict | None) -> tuple[int, Any]: ...


def load_token() -> str:
    if os.environ.get("GITHUB_TOKEN"):
        return os.environ["GITHUB_TOKEN"]
    try:
        m = re.search(r'GITHUB_PERSONAL_ACCESS_TOKEN=["\']?([^"\'\n]+)', SECRETS_ENV.read_text())
        if m:
            return m.group(1)
    except OSError:
        pass
    raise CatalogError(f"no GitHub token: set GITHUB_TOKEN or write it to {SECRETS_ENV}")


def http_transport(token: str) -> Transport:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "catalog-repin",
        "Content-Type": "application/json",
    }

    def call(method: str, path: str, body: dict | None) -> tuple[int, Any]:
        req = urllib.request.Request(
            f"https://api.github.com{path}",
            method=method,
            headers=headers,
            data=json.dumps(body).encode() if body is not None else None,
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                raw = r.read()
                return r.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")
        except urllib.error.URLError as e:
            raise CatalogError(f"network error on {method} {path}: {e.reason}") from e

    return call


class GitHub:
    """Thin client; every write goes through :meth:`write`, so dry-run is provable."""

    def __init__(self, transport: Transport, dry_run: bool = False) -> None:
        self.t = transport
        self.dry_run = dry_run
        self.writes: list[tuple[str, str]] = []

    def get(self, path: str, ok404: bool = False) -> Any:
        status, data = self.t("GET", path, None)
        if status == 404 and ok404:
            return None
        if status >= 300:
            raise ApiError(status, "GET", path, str(data))
        return data

    def paged(self, path: str) -> list[dict]:
        out: list[dict] = []
        sep = "&" if "?" in path else "?"
        for page in range(1, 51):
            batch = self.get(f"{path}{sep}per_page=100&page={page}")
            out += batch
            if len(batch) < 100:
                return out
        raise CatalogError(f"refusing to page past 5000 items on {path}")

    def write(self, method: str, path: str, body: dict) -> Any:
        if self.dry_run:
            raise CatalogError(f"BUG: write attempted in dry-run: {method} {path}")
        self.writes.append((method, path))
        status, data = self.t(method, path, body)
        if status >= 300:
            raise ApiError(status, method, path, str(data))
        return data


# --------------------------------------------------------------------------- #
# catalog content: parse, edit, validate (pure, offline)


def canonical(obj: Any) -> str:
    """The exact output of upstream tools/format.py (reproduced, not executed)."""
    return json.dumps(obj, indent=2) + "\n"


def find_entry(registry: Any, name: str = APP_NAME) -> dict:
    if not isinstance(registry, dict) or not isinstance(registry.get("apps"), list):
        raise CatalogError("registry has no `apps` list")
    hits = [a for a in registry["apps"] if isinstance(a, dict) and a.get("name") == name]
    if len(hits) != 1:
        raise CatalogError(f"expected exactly one `{name}` entry in apps, found {len(hits)}")
    src = hits[0].get("source")
    if not isinstance(src, dict) or src.get("type") != "git" or "ref" not in src:
        raise CatalogError(f"`{name}` entry has no git source with a ref")
    return hits[0]


def pinned_ref(raw: str, name: str = APP_NAME) -> str | None:
    try:
        return find_entry(json.loads(raw), name)["source"]["ref"]
    except (CatalogError, ValueError):
        return None


def edit_registry(raw: str, ref: str, app_repo: str = APP_REPO) -> str:
    if not SHA_RE.match(ref):
        raise CatalogError(f"ref must be a 40-hex lowercase commit SHA, got {ref!r}")
    try:
        registry = json.loads(raw)
    except ValueError as e:
        raise CatalogError(f"upstream registry is not valid JSON: {e}") from e
    if raw != canonical(registry):
        raise CatalogError(
            "upstream registry is not in tools/format.py form; refusing to reflow "
            "unrelated lines in the same PR"
        )
    entry = find_entry(registry)
    url = entry["source"].get("url", "")
    if url.removesuffix(".git") != f"https://github.com/{app_repo}":
        raise CatalogError(f"`{APP_NAME}` source url {url!r} is not {app_repo}")
    entry["source"]["ref"] = ref
    return canonical(registry)


def validate_change(old_raw: str, new_raw: str, ref: str, schema: dict | None = None,
                    *, dry_run: bool = False) -> list[str]:
    """Offline gate run in an isolated temp tree. Returns the checks that passed."""
    with tempfile.TemporaryDirectory(prefix="catalog-repin-") as tmp:
        work = Path(tmp)
        (work / "old.json").write_text(old_raw, encoding="utf-8")
        (work / "new.json").write_text(new_raw, encoding="utf-8")
        old = json.loads((work / "old.json").read_text(encoding="utf-8"))
        new = json.loads((work / "new.json").read_text(encoding="utf-8"))
    checks = ["registry parses as JSON (before and after)"]
    if new_raw != canonical(new):
        raise CatalogError("new registry is not in tools/format.py form")
    checks.append("new registry matches tools/format.py --check")
    if not SHA_RE.match(find_entry(new)["source"]["ref"]):
        raise CatalogError("new ref is not a 40-hex commit SHA")
    if find_entry(new)["source"]["ref"] != ref:
        raise CatalogError("new registry does not pin the requested ref")
    checks.append("ref is a 40-hex commit SHA")

    def rest(doc: dict) -> dict:
        return {k: v for k, v in doc.items() if k != "apps"}

    if rest(old) != rest(new):
        raise CatalogError("a top-level key other than apps changed")
    if len(old["apps"]) != len(new["apps"]):
        raise CatalogError("the number of apps changed")
    changed = [(a, b) for a, b in zip(old["apps"], new["apps"], strict=True) if a != b]
    if len(changed) != 1 or changed[0][1].get("name") != APP_NAME:
        raise CatalogError(f"expected exactly one changed app ({APP_NAME}), got {len(changed)}")
    before, after = (json.loads(json.dumps(x)) for x in changed[0])
    before["source"].pop("ref")
    after["source"].pop("ref")
    if before != after:
        raise CatalogError(f"a field other than source.ref changed in {APP_NAME}")
    checks.append(f"exactly one app changed ({APP_NAME}), only source.ref")
    diff = [
        line
        for line in difflib.unified_diff(old_raw.splitlines(), new_raw.splitlines(), lineterm="")
        if line[:1] in "+-" and not line.startswith(("+++", "---"))
    ]
    if len(diff) != 2:
        raise CatalogError(f"expected a one-line text diff, got {len(diff)} changed lines")
    checks.append("text diff is exactly one line")
    checks.append(_schema_check(new, schema, dry_run=dry_run))
    return checks


BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"

# Run in the backend's uv environment when this interpreter has no jsonschema.
# Data in, verdict out: the schema and the registry are files, never code.
_VALIDATOR = """
import json, sys
import jsonschema
schema = json.load(open(sys.argv[1], encoding="utf-8"))
registry = json.load(open(sys.argv[2], encoding="utf-8"))
v = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
errors = sorted(v.iter_errors(registry), key=lambda e: list(e.path))
print(json.dumps([e.message for e in errors[:1]]))
"""


def _schema_errors(registry: dict, schema: dict) -> list[str]:
    """First validation error, if any; raises CatalogError when no validator can run."""
    try:
        import jsonschema  # type: ignore[import-not-found]
    except ImportError:
        jsonschema = None
    if jsonschema is not None:
        # same validator class and format checker as upstream tools/validate.py
        validator = jsonschema.Draft202012Validator(
            schema, format_checker=jsonschema.FormatChecker())
        errors = sorted(validator.iter_errors(registry), key=lambda e: list(e.path))
        return [e.message for e in errors[:1]]
    with tempfile.TemporaryDirectory(prefix="catalog-repin-schema-") as tmp:
        files = [Path(tmp, "schema.json"), Path(tmp, "registry.json")]
        for path, doc in zip(files, (schema, registry), strict=True):
            path.write_text(json.dumps(doc), encoding="utf-8")
        try:
            r = subprocess.run(
                ["uv", "run", "--project", str(BACKEND_DIR), "--frozen", "--quiet",
                 "python", "-c", _VALIDATOR, *map(str, files)],
                capture_output=True, text=True, timeout=300, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise CatalogError(f"schema validation unavailable: {e}") from e
    if r.returncode != 0:
        raise CatalogError("schema validation unavailable: jsonschema could not run "
                           f"(uv run in {BACKEND_DIR.name}/ exited {r.returncode})")
    try:
        return list(json.loads(r.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError) as e:
        raise CatalogError("schema validation unavailable: unreadable validator output") from e


def _schema_check(registry: dict, schema: dict | None, *, dry_run: bool = False) -> str:
    """Validate against the upstream JSON Schema (data, not code). Mandatory for a
    real re-pin: no schema, or no validator, refuses instead of skipping. A dry
    run notes the gap and goes on, so a preview never needs the toolchain."""
    try:
        if schema is None:
            raise CatalogError("upstream schema/authored-registry.schema.json not found")
        errors = _schema_errors(registry, schema)
    except CatalogError as e:
        if dry_run:
            return f"schema check NOT run (fatal outside dry-run): {e}"
        raise
    if errors:
        raise CatalogError(f"schema validation failed: {errors[0]}")
    return "registry validates against schema/authored-registry.schema.json"


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v.split("-")[0].split("+")[0])[:3])


def mentions_version(text: str, version: str) -> bool:
    return re.search(rf"(?<![\d.]){re.escape(version)}(?![\d.])", text or "") is not None


def public_text_issues(*texts: str) -> list[str]:
    """Internal-term gate plus bin/scan-release over PR title/body/commit message."""
    issues = [f"internal term {m.group(0)!r}" for t in texts for m in INTERNAL_TERMS.finditer(t)]
    if SCANNER.is_file():
        with tempfile.TemporaryDirectory(prefix="catalog-repin-scan-") as tmp:
            Path(tmp, "pr.txt").write_text("\n".join(texts), encoding="utf-8")
            r = subprocess.run(
                [sys.executable, str(SCANNER), "--path", tmp],
                capture_output=True,
                text=True,
                check=False,
            )
            if r.returncode != 0:
                issues.append("scan-release: " + r.stdout.strip().replace("\n", "; ")[:300])
    return issues


# --------------------------------------------------------------------------- #
# remote orchestration


@dataclass
class Plan:
    action: str  # noop | update | create
    reason: str
    branch: str
    pr: dict | None = None
    notes: list[str] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)
    diff: str = ""
    url: str = ""
    commit: str = ""


def read_file(gh: GitHub, repo: str, path: str, ref: str) -> tuple[str, str] | None:
    """Return (text, blob sha) of ``path`` at ``ref``, or None if absent."""
    data = gh.get(f"/repos/{repo}/contents/{path}?ref={ref}", ok404=True)
    if not data or data.get("type") != "file":
        return None
    return base64.b64decode(data["content"]).decode("utf-8"), data["sha"]


def build_body(version: str, ref: str, old_ref: str | None, app_repo: str, source: str) -> str:
    lines = [
        f"Re-pins `{APP_NAME}` from `{(old_ref or 'unset')[:8]}` to `{ref[:8]}` for release "
        f"{version}.",
        "",
        f"`{ref}` is the head of the `release` branch of {app_repo}: the source commit plus "
        "one generated commit carrying the built `frontend/dist` and `ui/dist`, so the install "
        "needs no Node on the target machine.",
        "",
        f"User-facing changes: https://github.com/{app_repo}/blob/v{version}/CHANGELOG.md",
        "",
        "## Verified",
        "",
        f"- `{ref[:8]}` exists in {app_repo} and its `app.json` declares version {version}.",
    ]
    if source:
        lines.append(f"- Its parent `{source[:8]}` is the source commit tagged `v{version}`.")
    lines += [
        "- Branch built on the current upstream `main`; only `source.ref` of this entry "
        "changes (one-line diff).",
        "- `catalog/official-registry.json` parses and is in `tools/format.py --check` form.",
        "",
        "Generated by `bin/catalog-repin`.",
    ]
    return "\n".join(lines)


def check_release_ref(
    gh: GitHub, app_repo: str, version: str, ref: str, dry_run: bool, notes: list[str]
) -> str:
    """The ref must exist and declare ``version``. Returns its source (parent) commit."""
    commit = gh.get(f"/repos/{app_repo}/git/commits/{ref}", ok404=True)
    if commit is None:
        msg = f"ref {ref[:8]} not found in {app_repo}"
        if dry_run:
            notes.append(f"{msg} (fatal outside dry-run)")
            return ""
        raise CatalogError(msg)
    manifest = read_file(gh, app_repo, "app.json", ref)
    declared = json.loads(manifest[0]).get("version") if manifest else None
    if declared != version:
        raise CatalogError(f"app.json at {ref[:8]} declares version {declared!r}, not {version}")
    parents = [p["sha"] for p in commit.get("parents", [])]
    source = parents[0] if parents else ""
    # The tag names the reviewable source of this release; pinning a ref whose
    # tag is missing, or points elsewhere (a version that was not bumped), would
    # publish code no tag describes.
    tag = gh.get(f"/repos/{app_repo}/git/ref/tags/v{version}", ok404=True)
    problem = None
    if tag is None:
        problem = f"tag v{version} not found in {app_repo}"
    elif tag["object"]["sha"] != source:
        problem = (f"tag v{version} points at {tag['object']['sha'][:8]}, not the parent "
                   f"{source[:8]} of the release commit; bump the version")
    if problem:
        if not dry_run:
            raise CatalogError(problem)
        notes.append(f"{problem} (fatal outside dry-run)")
    head = gh.get(f"/repos/{app_repo}/git/ref/heads/release", ok404=True)
    if head and head["object"]["sha"] != ref:
        notes.append(f"release branch head is {head['object']['sha'][:8]}, not {ref[:8]}")
    return source


def classify(gh: GitHub, version: str, ref: str | None, fork: str) -> dict:
    """Enumerate open+closed PRs and fork branches that concern this app."""
    branch = f"{APP_NAME}-{version}"
    prs = gh.paged(f"/repos/{UPSTREAM}/pulls?state=all")
    related = []
    for pr in prs:
        head_ref = pr["head"]["ref"]
        text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}".lower()
        if not (head_ref.startswith(APP_NAME) or APP_NAME in text):
            continue
        file = read_file(gh, UPSTREAM, REGISTRY_PATH, pr["head"]["sha"])
        repo = (pr["head"].get("repo") or {}).get("full_name", "")
        related.append(
            {
                "number": pr["number"],
                "url": pr["html_url"],
                "state": pr["state"],
                "merged": bool(pr.get("merged_at")),
                "head_ref": head_ref,
                "head_repo": repo,
                "head_sha": pr["head"]["sha"],
                "pins": pinned_ref(file[0]) if file else None,
                # Only a PR whose head this tool owns (the fork) can be updated or
                # can stand for this release; anyone else's PR never blocks it.
                "ours": repo == fork,
                "same_version": repo == fork and (
                    head_ref == branch or mentions_version(pr.get("title") or "", version)),
            }
        )
    for r in related:
        r["same_ref"] = ref is not None and r["pins"] == ref
    branches = [
        b["name"] for b in gh.paged(f"/repos/{fork}/branches") if b["name"].startswith(APP_NAME)
    ]
    return {"related": related, "branches": branches, "scanned": len(prs)}


def plan_repin(
    gh: GitHub, version: str, ref: str | None, app_repo: str = APP_REPO, fork: str = FORK
) -> tuple[Plan, dict]:
    if not VERSION_RE.match(version):
        raise CatalogError(f"version must look like 1.2.3, got {version!r}")
    if ref is not None and not SHA_RE.match(ref):
        raise CatalogError(f"ref must be a 40-hex lowercase commit SHA, got {ref!r}")
    branch = f"{APP_NAME}-{version}"
    notes: list[str] = []

    main_sha = gh.get(f"/repos/{UPSTREAM}/git/ref/heads/{BASE_BRANCH}")["object"]["sha"]
    main_commit = gh.get(f"/repos/{UPSTREAM}/git/commits/{main_sha}")
    file = read_file(gh, UPSTREAM, REGISTRY_PATH, main_sha)
    if file is None:
        raise CatalogError(f"{REGISTRY_PATH} not found on {UPSTREAM}@{BASE_BRANCH}")
    old_raw, old_blob = file
    try:
        old_ref = find_entry(json.loads(old_raw))["source"]["ref"]
    except ValueError as e:
        raise CatalogError(f"upstream registry is not valid JSON: {e}") from e
    ctx = {
        "main_sha": main_sha,
        "main_tree": main_commit["tree"]["sha"],
        "old_raw": old_raw,
        "old_blob": old_blob,
        "old_ref": old_ref,
        "source": "",
    }

    found = classify(gh, version, ref, fork)
    notes.append(
        f"scanned {found['scanned']} PRs, {len(found['related'])} mention {APP_NAME}; "
        f"fork branches: {', '.join(found['branches']) or 'none'}"
    )
    for r in found["related"]:
        state = "merged" if r["merged"] else r["state"]
        notes.append(
            f"  PR #{r['number']} {state} {r['head_repo'] or '?'}:{r['head_ref']} pins "
            f"{(r['pins'] or '?')[:8]}"
        )
        if r["state"] == "open" and not r["ours"]:
            notes.append(
                f"open PR #{r['number']} from {r['head_repo'] or '?'} is not ours; ignored")
        elif r["state"] == "open" and not r["same_ref"] and not r["same_version"]:
            notes.append(
                f"stale open PR #{r['number']} ({r['head_ref']}, pins "
                f"{(r['pins'] or '?')[:8]}) left untouched"
            )

    def done(action: str, reason: str, pr: dict | None = None) -> tuple[Plan, dict]:
        p = Plan(action, reason, branch, pr=pr, notes=notes, url=pr["url"] if pr else "")
        return p, ctx

    if ref is not None and old_ref == ref:
        return done("noop", f"{UPSTREAM}@{BASE_BRANCH} already pins {ref[:8]}")
    merged = [r for r in found["related"] if r["merged"] and r["same_ref"]]
    if merged:
        return done("noop", f"merged PR #{merged[0]['number']} already pinned {ref[:8]}", merged[0])
    open_same_ref = [r for r in found["related"]
                     if r["state"] == "open" and r["same_ref"] and r["ours"]]
    if open_same_ref:
        return done(
            "noop",
            f"open PR #{open_same_ref[0]['number']} already pins {ref[:8]}",
            open_same_ref[0],
        )

    # never move the catalog backwards (a late retry of an older version)
    main_manifest = read_file(gh, app_repo, "app.json", old_ref) if SHA_RE.match(old_ref) else None
    main_version = json.loads(main_manifest[0]).get("version") if main_manifest else None
    if main_version and version_tuple(main_version) > version_tuple(version):
        raise CatalogError(
            f"main already pins {main_version} ({old_ref[:8]}); refusing to "
            f"re-pin to the older {version}"
        )

    open_same_version = [r for r in found["related"] if r["state"] == "open" and r["same_version"]]
    if len(open_same_version) > 1:
        nums = ", ".join(f"#{r['number']}" for r in open_same_version)
        raise CatalogError(f"several open PRs for {version} ({nums}); close the extras first")
    if open_same_version:
        r = open_same_version[0]
        plan = Plan(
            "update",
            f"open PR #{r['number']} for {version} pins "
            f"{(r['pins'] or '?')[:8]}; its branch moves to the new ref",
            r["head_ref"],
            pr=r,
            notes=notes,
            url=r["url"],
        )
        return plan, ctx
    for r in found["related"]:
        if r["head_ref"] == branch and r["state"] == "closed" and not r["merged"]:
            notes.append(f"closed unmerged PR #{r['number']} used {branch}; opening a new one")
    exists = branch in found["branches"]
    return done(
        "create",
        f"no open or merged PR pins this release; "
        f"{'reuse' if exists else 'create'} {fork}:{branch} and open a PR",
    )


def repin(
    version: str,
    ref: str | None,
    *,
    transport: Transport,
    dry_run: bool = False,
    app_repo: str = APP_REPO,
    fork: str = FORK,
    log: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep,
) -> Plan:
    """Run the whole re-pin. Raises CatalogError on any failure; idempotent on retry."""
    gh = GitHub(transport, dry_run=dry_run)
    plan, ctx = plan_repin(gh, version, ref, app_repo, fork)
    if ref is not None:
        ctx["source"] = check_release_ref(gh, app_repo, version, ref, dry_run, plan.notes)
    for n in plan.notes:
        log(f"catalog: {n}")
    log(f"catalog: decision {plan.action.upper()}: {plan.reason}")
    if plan.url:
        log(f"catalog: PR {plan.url}")
    if plan.action == "noop":
        return plan
    if ref is None:
        log("catalog: ref unknown until the release commit exists; stopping at discovery")
        return plan

    new_raw = edit_registry(ctx["old_raw"], ref, app_repo)
    schema_file = read_file(gh, UPSTREAM, "schema/authored-registry.schema.json", ctx["main_sha"])
    schema = json.loads(schema_file[0]) if schema_file else None
    plan.checks = validate_change(ctx["old_raw"], new_raw, ref, schema, dry_run=dry_run)
    plan.diff = "\n".join(
        line
        for line in difflib.unified_diff(
            ctx["old_raw"].splitlines(),
            new_raw.splitlines(),
            f"a/{REGISTRY_PATH}",
            f"b/{REGISTRY_PATH}",
            lineterm="",
            n=1,
        )
    )
    for c in plan.checks:
        log(f"catalog: check ok: {c}")
    log(plan.diff)

    title = f"chore: re-pin {APP_NAME} to {version}"
    body = build_body(version, ref, ctx["old_ref"], app_repo, ctx["source"])
    message = f"{title}\n\nMoves source.ref to the {version} release commit {ref}."
    issues = public_text_issues(title, body, message)
    if issues:
        raise CatalogError("PR text failed the public-content gate: " + "; ".join(issues))
    log("catalog: check ok: PR title/body/commit message pass the public-content gate")

    head = f"{fork.split('/')[0]}:{plan.branch}"
    if dry_run:
        verb = "update the branch of" if plan.action == "update" else "open"
        log(
            f"catalog: DRY-RUN would build {fork}:{plan.branch} on {UPSTREAM}@"
            f"{ctx['main_sha'][:8]} and {verb} PR '{title}' ({head} -> {BASE_BRANCH}); "
            "no writes made"
        )
        return plan

    # the fork must see the upstream commit to parent on it (shared object network)
    if gh.get(f"/repos/{fork}/git/commits/{ctx['main_sha']}", ok404=True) is None:
        raise CatalogError(
            f"{fork} cannot see upstream commit {ctx['main_sha'][:8]}; "
            "is it still a fork of the catalog?"
        )
    blob = gh.write(
        "POST",
        f"/repos/{fork}/git/blobs",
        {"content": base64.b64encode(new_raw.encode()).decode(), "encoding": "base64"},
    )
    tree = gh.write(
        "POST",
        f"/repos/{fork}/git/trees",
        {
            "base_tree": ctx["main_tree"],
            "tree": [{"path": REGISTRY_PATH, "mode": "100644", "type": "blob", "sha": blob["sha"]}],
        },
    )
    commit = gh.write(
        "POST",
        f"/repos/{fork}/git/commits",
        {"message": message, "tree": tree["sha"], "parents": [ctx["main_sha"]]},
    )
    plan.commit = commit["sha"]
    ref_path = f"/repos/{fork}/git/refs/heads/{plan.branch}"
    if gh.get(ref_path, ok404=True):
        gh.write("PATCH", ref_path, {"sha": commit["sha"], "force": True})
    else:
        gh.write(
            "POST",
            f"/repos/{fork}/git/refs",
            {"ref": f"refs/heads/{plan.branch}", "sha": commit["sha"]},
        )

    # verify the branch and the file bytes before any PR exists
    branch_sha = gh.get(ref_path)["object"]["sha"]
    if branch_sha != commit["sha"]:
        raise CatalogError(f"branch {plan.branch} is at {branch_sha[:8]}, not {commit['sha'][:8]}")
    remote = read_file(gh, fork, REGISTRY_PATH, commit["sha"])
    if remote is None or remote[1] != blob["sha"] or remote[0] != new_raw:
        raise CatalogError(f"{REGISTRY_PATH} on {plan.branch} does not match what was written")
    log(
        f"catalog: branch {fork}:{plan.branch} at {commit['sha'][:8]}, blob {blob['sha'][:8]} "
        "verified"
    )

    number = plan.pr["number"] if plan.pr else None
    if number is None:
        # last-moment dedup: someone may have opened it since discovery
        existing = gh.get(f"/repos/{UPSTREAM}/pulls?state=open&head={head}")
        if existing:
            number, plan.url = existing[0]["number"], existing[0]["html_url"]
        else:
            pr = gh.write(
                "POST",
                f"/repos/{UPSTREAM}/pulls",
                {
                    "title": title,
                    "head": head,
                    "base": BASE_BRANCH,
                    "body": body,
                    "maintainer_can_modify": True,
                },
            )
            number, plan.url = pr["number"], pr["html_url"]
    for _ in range(6):
        pr = gh.get(f"/repos/{UPSTREAM}/pulls/{number}")
        if pr["head"]["sha"] == commit["sha"]:
            break
        sleep(2)
    else:
        raise CatalogError(f"PR #{number} head is {pr['head']['sha'][:8]}, not {commit['sha'][:8]}")
    log(f"catalog: PR #{number} head verified at {commit['sha'][:8]}: {plan.url}")
    return plan


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(
        prog="catalog-repin",
        description=f"Open (or update) the one PR that pins {APP_NAME} in {UPSTREAM}.",
    )
    ap.add_argument("--version", required=True, help="release version, e.g. 3.4.0")
    ap.add_argument("--ref", required=True, help="40-hex release commit SHA to pin")
    ap.add_argument("--dry-run", action="store_true", help="read and decide only; zero writes")
    ap.add_argument("--app-repo", default=APP_REPO)
    ap.add_argument("--fork", default=FORK)
    a = ap.parse_args(argv)
    try:
        repin(
            a.version,
            a.ref,
            transport=http_transport(load_token()),
            dry_run=a.dry_run,
            app_repo=a.app_repo,
            fork=a.fork,
        )
    except CatalogError as e:
        print(f"catalog: FAILED: {e}", file=sys.stderr)
        return 1
    return 0
