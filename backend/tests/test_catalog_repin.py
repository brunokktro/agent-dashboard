"""catalog re-pin: the decision table and the writes, against an in-memory GitHub.

No network: `FakeGitHub` implements the handful of REST/Git Data endpoints the
module uses, with a shared object store (forks share objects on GitHub) and an
open PR's head that follows its branch, as on GitHub.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import re
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

BIN = Path(__file__).parents[2] / "bin"
sys.path.insert(0, str(BIN))
import catalog_repin as cr  # noqa: E402

OLD_REF = "1" * 40
NEW_REF = "a" * 40
OTHER_REF = "b" * 40
VERSION = "3.4.0"


def registry(ref: str = OLD_REF, extra_apps: list | None = None) -> dict:
    return {
        "schemaVersion": 1,
        "apps": [
            {"name": "todo-ledger", "source": {"type": "git", "url": "https://x/t", "ref": "r"}},
            {
                "name": "agent-dashboard",
                "source": {
                    "type": "git",
                    "url": "https://github.com/brunokktro/agent-dashboard.git",
                    "ref": ref,
                },
                "categories": ["agents-automation"],
                "note": "Pinned to the release branch.",
            },
            *(extra_apps or []),
        ],
        "removed": [],
        "reinstated": [],
    }


class FakeGitHub:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, dict[str, str]] = {cr.UPSTREAM: {}, cr.FORK: {}, cr.APP_REPO: {}}
        self.pulls: list[dict] = []
        self.writes: list[tuple[str, str]] = []
        self.fail: set[tuple[str, str]] = set()  # (method, path regex)

    # ---- object helpers
    def _sha(self, *parts: object) -> str:
        return hashlib.sha1(repr(parts).encode()).hexdigest()

    def blob(self, data: bytes) -> str:
        sha = self._sha("blob", data)
        self.blobs[sha] = data
        return sha

    def commit(self, files: dict[str, str], parents: list[str], msg: str = "c") -> str:
        tree = {p: self.blob(c.encode()) for p, c in files.items()}
        tsha = self._sha("tree", sorted(tree.items()))
        self.trees[tsha] = tree
        sha = self._sha("commit", tsha, parents, msg)
        self.commits[sha] = {"tree": tsha, "parents": parents, "message": msg}
        return sha

    def files_at(self, commit: str) -> dict[str, str]:
        tree = self.trees[self.commits[commit]["tree"]]
        return {p: self.blobs[s].decode() for p, s in tree.items()}

    def resolve(self, repo: str, ref: str) -> str | None:
        if ref in self.commits:
            return ref
        return self.refs[repo].get(f"heads/{ref}")

    def pr(self, number: int, state: str, head_ref: str, sha: str, title: str,
           merged: bool = False, head_repo: str = cr.FORK) -> dict:
        p = {"number": number, "state": state, "merged": merged, "head_ref": head_ref,
             "head_repo": head_repo, "sha": sha, "title": title, "body": ""}
        self.pulls.append(p)
        if state == "open":
            self.refs[head_repo][f"heads/{head_ref}"] = sha
        return p

    def pr_json(self, p: dict) -> dict:
        sha = p["sha"]
        if p["state"] == "open":
            sha = self.refs[p["head_repo"]].get(f"heads/{p['head_ref']}", sha)
        return {
            "number": p["number"], "state": p["state"], "title": p["title"], "body": p["body"],
            "merged_at": "2026-01-01T00:00:00Z" if p["merged"] else None,
            "html_url": f"https://github.com/{cr.UPSTREAM}/pull/{p['number']}",
            "head": {"ref": p["head_ref"], "sha": sha, "repo": {"full_name": p["head_repo"]}},
        }

    # ---- transport
    def __call__(self, method: str, path: str, body: dict | None):
        for m, rx in self.fail:
            if m == method and re.search(rx, path):
                return 500, "boom"
        if method != "GET":
            self.writes.append((method, path))
        u = urlsplit(path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        m = re.match(r"^/repos/([^/]+/[^/]+)/(.*)$", u.path)
        repo, rest = m.group(1), m.group(2)

        if method == "GET" and (g := re.match(r"git/refs?/(heads|tags)/(.+)$", rest)):
            sha = self.refs[repo].get(f"{g.group(1)}/{g.group(2)}")
            return (200, {"object": {"sha": sha}}) if sha else (404, "nf")
        if method == "GET" and (g := re.match(r"git/commits/(\w+)$", rest)):
            c = self.commits.get(g.group(1))
            if c is None:
                return 404, "nf"
            return 200, {"sha": g.group(1), "tree": {"sha": c["tree"]},
                         "parents": [{"sha": p} for p in c["parents"]]}
        if method == "GET" and (g := re.match(r"contents/(.+)$", rest)):
            commit = self.resolve(repo, q["ref"])
            if commit is None:
                return 404, "nf"
            bsha = self.trees[self.commits[commit]["tree"]].get(g.group(1))
            if bsha is None:
                return 404, "nf"
            return 200, {"type": "file", "sha": bsha,
                         "content": base64.b64encode(self.blobs[bsha]).decode()}
        if method == "GET" and rest == "pulls":
            items = [self.pr_json(p) for p in self.pulls]
            if q.get("state") == "open":
                items = [p for p in items if p["state"] == "open"]
            if "head" in q:
                owner, ref = q["head"].split(":")
                items = [p for p in items if p["head"]["ref"] == ref
                         and p["head"]["repo"]["full_name"].startswith(owner + "/")]
            page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
            return 200, items[(page - 1) * per: page * per]
        if method == "GET" and (g := re.match(r"pulls/(\d+)$", rest)):
            p = next(p for p in self.pulls if p["number"] == int(g.group(1)))
            return 200, self.pr_json(p)
        if method == "GET" and rest == "branches":
            names = [k[6:] for k in self.refs[repo] if k.startswith("heads/")]
            page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
            return 200, [{"name": n} for n in names][(page - 1) * per: page * per]
        if method == "POST" and rest == "git/blobs":
            return 201, {"sha": self.blob(base64.b64decode(body["content"]))}
        if method == "POST" and rest == "git/trees":
            tree = dict(self.trees[body["base_tree"]])
            tree.update({e["path"]: e["sha"] for e in body["tree"]})
            tsha = self._sha("tree", sorted(tree.items()))
            self.trees[tsha] = tree
            return 201, {"sha": tsha}
        if method == "POST" and rest == "git/commits":
            sha = self._sha("commit", body["tree"], body["parents"], body["message"])
            self.commits[sha] = {"tree": body["tree"], "parents": body["parents"],
                                 "message": body["message"]}
            return 201, {"sha": sha}
        if method == "POST" and rest == "git/refs":
            key = body["ref"].removeprefix("refs/")
            if key in self.refs[repo]:
                return 422, "exists"
            self.refs[repo][key] = body["sha"]
            return 201, {}
        if method == "PATCH" and (g := re.match(r"git/refs/(heads/.+)$", rest)):
            self.refs[repo][g.group(1)] = body["sha"]
            return 200, {}
        if method == "POST" and rest == "pulls":
            owner, ref = body["head"].split(":")
            number = max([p["number"] for p in self.pulls], default=0) + 1
            p = {"number": number, "state": "open", "merged": False, "head_ref": ref,
                 "head_repo": f"{owner}/KiroCrewApps", "sha": "", "title": body["title"],
                 "body": body["body"]}
            self.pulls.append(p)
            return 201, self.pr_json(p)
        raise AssertionError(f"unhandled {method} {path}")


# A small schema in the upstream's draft, enough to prove validation really runs.
SCHEMA = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["schemaVersion", "apps"],
    "properties": {
        "schemaVersion": {"const": 1},
        "apps": {"type": "array", "items": {
            "type": "object", "required": ["name", "source"],
            "properties": {"source": {"type": "object", "required": ["type", "url", "ref"],
                                      "properties": {"ref": {"type": "string", "minLength": 1}}}},
        }},
    },
}
SCHEMA_PATH = "schema/authored-registry.schema.json"


@pytest.fixture
def gh() -> FakeGitHub:
    """Upstream main pins OLD_REF; the fork's main is far behind; the release exists."""
    f = FakeGitHub()
    base = f.commit({cr.REGISTRY_PATH: cr.canonical(registry()), "README.md": "v1"}, [])
    f.refs[cr.FORK]["heads/main"] = base  # fork stuck here
    up = f.commit({cr.REGISTRY_PATH: cr.canonical(registry()), "README.md": "v2",
                   "tools/format.py": "# upstream only", SCHEMA_PATH: json.dumps(SCHEMA)}, [base])
    f.refs[cr.UPSTREAM]["heads/main"] = up
    old_src = f.commit({"app.json": json.dumps({"version": "3.3.5"})}, [])
    f.commits[OLD_REF] = f.commits.pop(old_src)
    source = f.commit({"app.json": json.dumps({"version": VERSION})}, [], "source")
    f.commits[NEW_REF] = {**f.commits[source], "parents": [source]}
    f.refs[cr.APP_REPO] = {"heads/release": NEW_REF, f"tags/v{VERSION}": source}
    return f


def run(gh: FakeGitHub, ref: str = NEW_REF, version: str = VERSION, **kw) -> cr.Plan:
    return cr.repin(version, ref, transport=gh, log=lambda _m: None, sleep=lambda _s: None, **kw)


def open_prs(gh: FakeGitHub) -> list[dict]:
    return [p for p in gh.pulls if p["state"] == "open"]


def only_ref_changed(before: str, after: str, ref: str) -> None:
    old, new = json.loads(before), json.loads(after)
    old["apps"][1]["source"]["ref"] = ref
    assert old == new
    assert after == cr.canonical(new)


def test_new_pr_built_on_upstream_main_not_fork_main(gh: FakeGitHub):
    up = gh.refs[cr.UPSTREAM]["heads/main"]
    plan = run(gh)
    assert plan.action == "create"
    prs = open_prs(gh)
    assert len(prs) == 1 and prs[0]["head_ref"] == f"agent-dashboard-{VERSION}"
    assert prs[0]["title"] == f"chore: re-pin agent-dashboard to {VERSION}"
    head = gh.refs[cr.FORK][f"heads/agent-dashboard-{VERSION}"]
    assert gh.commits[head]["parents"] == [up]
    before, after = gh.files_at(up), gh.files_at(head)
    assert after["tools/format.py"] == "# upstream only"  # upstream content, not fork main
    assert {p for p in after if after[p] != before[p]} == {cr.REGISTRY_PATH}
    only_ref_changed(before[cr.REGISTRY_PATH], after[cr.REGISTRY_PATH], NEW_REF)
    assert gh.refs[cr.FORK]["heads/main"] != up  # fork main untouched
    assert gh.pr_json(prs[0])["head"]["sha"] == head
    assert not cr.INTERNAL_TERMS.search(prs[0]["title"] + prs[0]["body"])


def test_retry_after_success_is_a_noop(gh: FakeGitHub):
    run(gh)
    writes = len(gh.writes)
    plan = run(gh)
    assert plan.action == "noop" and plan.url.endswith("/pull/1")
    assert len(gh.writes) == writes
    assert len(open_prs(gh)) == 1


def test_open_pr_same_ref_is_noop(gh: FakeGitHub):
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(NEW_REF))}, [])
    gh.pr(7, "open", "agent-dashboard-x", c, "chore: re-pin agent-dashboard")
    plan = run(gh)
    assert plan.action == "noop" and plan.url.endswith("/pull/7")
    assert gh.writes == []


def test_merged_pr_same_ref_is_noop(gh: FakeGitHub):
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(NEW_REF))}, [])
    gh.pr(5, "closed", f"agent-dashboard-{VERSION}", c, "re-pin", merged=True)
    assert run(gh).action == "noop"
    assert gh.writes == []


def test_main_already_pins_ref_is_noop(gh: FakeGitHub):
    gh.refs[cr.UPSTREAM]["heads/main"] = gh.commit(
        {cr.REGISTRY_PATH: cr.canonical(registry(NEW_REF))}, [])
    assert run(gh).action == "noop"
    assert gh.writes == []


def test_stale_open_pr_is_left_untouched(gh: FakeGitHub):
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(OTHER_REF))}, [])
    gh.pr(9, "open", "agent-dashboard-3.3.9", c, "chore: re-pin agent-dashboard to 3.3.9")
    plan = run(gh)
    assert plan.action == "create"
    assert gh.refs[cr.FORK]["heads/agent-dashboard-3.3.9"] == c
    assert len(open_prs(gh)) == 2
    assert any("stale open PR #9" in n for n in plan.notes)


def test_same_version_open_pr_with_other_ref_moves_its_branch(gh: FakeGitHub):
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(OTHER_REF))}, [])
    gh.pr(11, "open", f"agent-dashboard-{VERSION}", c, f"chore: re-pin to {VERSION}")
    plan = run(gh)
    assert plan.action == "update" and plan.url.endswith("/pull/11")
    assert len(open_prs(gh)) == 1 and ("POST", f"/repos/{cr.UPSTREAM}/pulls") not in gh.writes
    head = gh.pr_json(gh.pulls[0])["head"]["sha"]
    assert head == plan.commit and cr.pinned_ref(gh.files_at(head)[cr.REGISTRY_PATH]) == NEW_REF


def test_pr_opened_during_the_run_is_reused_not_duplicated(gh: FakeGitHub):
    """Another run opened the PR between discovery and creation: last-moment dedup."""
    real = gh.__call__

    def racing(method, path, body):
        status, data = real(method, path, body)
        if method == "POST" and path.endswith("/git/refs") and not gh.pulls:
            gh.pr(42, "open", f"agent-dashboard-{VERSION}", body["sha"], "racing run")
        return status, data

    plan = cr.repin(VERSION, NEW_REF, transport=racing, log=lambda _m: None,
                    sleep=lambda _s: None)
    assert plan.url.endswith("/pull/42")
    assert len(gh.pulls) == 1 and ("POST", f"/repos/{cr.UPSTREAM}/pulls") not in gh.writes


def test_dry_run_makes_zero_writes(gh: FakeGitHub):
    plan = run(gh, dry_run=True)
    assert plan.action == "create" and gh.writes == []
    assert '"ref": "' + NEW_REF in plan.diff


@pytest.mark.parametrize(
    "raw, msg",
    [
        ("{not json", "not valid JSON"),
        (cr.canonical({"apps": []}), "found 0"),
        (cr.canonical(registry(extra_apps=[registry()["apps"][1]])), "found 2"),
        (json.dumps(registry()), "not in tools/format.py form"),
    ],
)
def test_bad_registry_fails_before_any_write(gh: FakeGitHub, raw: str, msg: str):
    gh.refs[cr.UPSTREAM]["heads/main"] = gh.commit({cr.REGISTRY_PATH: raw}, [])
    with pytest.raises(cr.CatalogError, match=msg):
        run(gh)
    assert gh.writes == []


def test_refuses_to_move_catalog_backwards(gh: FakeGitHub):
    with pytest.raises(cr.CatalogError, match="older"):
        run(gh, version="3.3.0")
    assert gh.writes == []


def test_ref_must_declare_the_version(gh: FakeGitHub):
    with pytest.raises(cr.CatalogError, match="declares version"):
        run(gh, version="3.4.1")
    with pytest.raises(cr.CatalogError, match="40-hex"):
        run(gh, ref="abc")
    assert gh.writes == []


def test_validate_change_rejects_more_than_the_ref():
    old = cr.canonical(registry())
    other = registry(NEW_REF)
    other["apps"][1]["note"] = "edited"
    with pytest.raises(cr.CatalogError, match="other than source.ref"):
        cr.validate_change(old, cr.canonical(other), NEW_REF)
    other = registry(NEW_REF)
    other["apps"][0]["source"]["ref"] = "moved"
    with pytest.raises(cr.CatalogError, match="exactly one changed app"):
        cr.validate_change(old, cr.canonical(other), NEW_REF)


def test_public_text_gate_and_version_matching():
    assert cr.public_text_issues("chore: re-pin agent-dashboard to 3.4.0") == []
    # built at runtime so this public file never spells the term out
    assert cr.public_text_issues("see the " + "Builder " + "Tool" + "box" + " install")
    assert cr.mentions_version("re-pin to 3.4.0", "3.4.0")
    assert not cr.mentions_version("re-pin to 3.4.01", "3.4.0")


def load_make_release():
    loader = importlib.machinery.SourceFileLoader("make_release", str(BIN / "make-release"))
    spec = importlib.util.spec_from_loader("make_release", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_api_failure_after_release_keeps_release_and_prints_retry(gh, capsys):
    mr = load_make_release()
    app_refs = dict(gh.refs[cr.APP_REPO])
    gh.fail = {("POST", r"/pulls$")}
    rc = mr.catalog_step(VERSION, NEW_REF, cr.APP_REPO, False, "t", transport=gh)
    err = capsys.readouterr().err
    assert rc == 3
    assert "PUBLISHED" in err and "catalog pin FAILED" in err
    assert f"bin/catalog-repin --version {VERSION} --ref {NEW_REF}" in err
    assert gh.refs[cr.APP_REPO] == app_refs  # release branch and tag untouched
    assert not any(cr.APP_REPO in p for _m, p in gh.writes)
    assert open_prs(gh) == []

    gh.fail = set()  # the retry reuses the branch and opens exactly one PR
    assert run(gh).action == "create"
    assert len(open_prs(gh)) == 1
    assert run(gh).action == "noop"


def test_no_catalog_skips_without_calls(gh, capsys):
    mr = load_make_release()
    assert mr.catalog_step(VERSION, NEW_REF, cr.APP_REPO, True, "t", transport=gh) == 0
    assert "--no-catalog" in capsys.readouterr().out and gh.writes == []


# ── tag integrity ────────────────────────────────────────────────────────────
@pytest.mark.parametrize("tag", ["c" * 40, None], ids=["tag-on-another-commit", "tag-missing"])
def test_release_ref_with_a_wrong_or_missing_tag_is_fatal(gh: FakeGitHub, tag):
    if tag is None:
        del gh.refs[cr.APP_REPO][f"tags/v{VERSION}"]
    else:
        gh.refs[cr.APP_REPO][f"tags/v{VERSION}"] = tag   # an older release kept the version
    with pytest.raises(cr.CatalogError, match=f"tag v{VERSION}"):
        run(gh)
    assert gh.writes == [] and open_prs(gh) == []


def test_dry_run_notes_a_wrong_tag_instead_of_failing(gh: FakeGitHub):
    gh.refs[cr.APP_REPO][f"tags/v{VERSION}"] = "c" * 40
    plan = run(gh, dry_run=True)
    assert gh.writes == []
    assert any(f"tag v{VERSION}" in n and "fatal outside dry-run" in n for n in plan.notes)


# ── dedup ignores PRs this tool does not own ─────────────────────────────────
def _stranger(gh: FakeGitHub, pins: str, title: str, number: int = 901) -> None:
    gh.refs.setdefault("stranger/KiroCrewApps", {})
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(pins))}, [])
    gh.pr(number, "open", "patch-1", c, title, head_repo="stranger/KiroCrewApps")


def test_foreign_pr_mentioning_the_version_cannot_block(gh: FakeGitHub):
    _stranger(gh, OTHER_REF, f"agent-dashboard {VERSION} typo")
    plan = run(gh)
    assert plan.action == "create"
    ours = [p for p in open_prs(gh) if p["head_repo"] == cr.FORK]
    assert len(ours) == 1 and ours[0]["head_ref"] == f"agent-dashboard-{VERSION}"
    assert any("#901" in n and "not ours" in n for n in plan.notes)


def test_foreign_pr_pinning_the_same_ref_is_not_a_noop(gh: FakeGitHub):
    _stranger(gh, NEW_REF, "chore: re-pin agent-dashboard")
    assert run(gh).action == "create"


def test_fork_owned_same_version_pr_is_still_updated(gh: FakeGitHub):
    """Control for the two above: our own PR is still the one that moves."""
    _stranger(gh, OTHER_REF, f"agent-dashboard {VERSION}", number=902)
    c = gh.commit({cr.REGISTRY_PATH: cr.canonical(registry(OTHER_REF))}, [])
    gh.pr(11, "open", f"agent-dashboard-{VERSION}", c, f"chore: re-pin to {VERSION}")
    plan = run(gh)
    assert plan.action == "update" and plan.url.endswith("/pull/11")


# ── schema validation is mandatory outside dry-run ───────────────────────────
def _drop_schema(gh: FakeGitHub) -> None:
    files = gh.files_at(gh.refs[cr.UPSTREAM]["heads/main"])
    files.pop(SCHEMA_PATH)
    gh.refs[cr.UPSTREAM]["heads/main"] = gh.commit(files, [])


def test_missing_schema_is_fatal_outside_dry_run(gh: FakeGitHub):
    _drop_schema(gh)
    with pytest.raises(cr.CatalogError, match="schema"):
        run(gh)
    assert gh.writes == []


def test_missing_schema_is_noted_in_dry_run(gh: FakeGitHub):
    _drop_schema(gh)
    plan = run(gh, dry_run=True)
    assert any("NOT run" in c and "fatal outside dry-run" in c for c in plan.checks)


def test_schema_violation_is_fatal(gh: FakeGitHub):
    bad = json.loads(json.dumps(SCHEMA))
    bad["properties"]["schemaVersion"] = {"const": 2}
    files = gh.files_at(gh.refs[cr.UPSTREAM]["heads/main"])
    files[SCHEMA_PATH] = json.dumps(bad)
    gh.refs[cr.UPSTREAM]["heads/main"] = gh.commit(files, [])
    with pytest.raises(cr.CatalogError, match="schema validation failed"):
        run(gh)
    assert gh.writes == []


def test_schema_passes_and_is_reported(gh: FakeGitHub):
    plan = run(gh)
    assert "registry validates against schema/authored-registry.schema.json" in plan.checks


def test_no_validator_is_fatal_never_a_silent_skip(gh: FakeGitHub, monkeypatch):
    import builtins

    real_import = builtins.__import__

    def no_jsonschema(name, *a, **k):
        if name == "jsonschema":
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_jsonschema)
    monkeypatch.setenv("PATH", "/nonexistent")          # no uv either
    with pytest.raises(cr.CatalogError, match="schema validation unavailable"):
        run(gh)
    assert gh.writes == []


def test_validator_falls_back_to_the_backend_uv_environment(monkeypatch):
    """No jsonschema in this interpreter: the check runs through ``uv run``."""
    import builtins
    import shutil

    if shutil.which("uv") is None:
        pytest.skip("uv not on PATH")
    real_import = builtins.__import__

    def no_jsonschema(name, *a, **k):
        if name == "jsonschema":
            raise ImportError(name)
        return real_import(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", no_jsonschema)
    assert cr._schema_errors(registry(NEW_REF), SCHEMA) == []
    bad = registry(NEW_REF)
    bad["schemaVersion"] = 9
    assert cr._schema_errors(bad, SCHEMA)


# ── make-release: the tag is checked before the first GitHub write ───────────
class _Api:
    def __init__(self, tags: dict[str, str]):
        self.tags = tags
        self.calls: list[tuple[str, str]] = []

    def __call__(self, path: str, method: str = "GET", body=None, ok404: bool = False):
        self.calls.append((method, path))
        if method != "GET":
            raise AssertionError(f"write before the tag check: {method} {path}")
        m = re.search(r"/git/refs/tags/(.+)$", path)
        if m and m.group(1) in self.tags:
            return {"object": {"sha": self.tags[m.group(1)]}}
        return None


def test_release_manifest_omits_source_only_enable_hook():
    """The release ships prebuilt bundles; its manifest must not require the
    source-only build hook, which KiroCrew cannot run on native Windows."""
    mr = load_make_release()
    source = json.loads((BIN.parent / "app.json").read_text(encoding="utf-8"))
    assert source["setup"]["onEnable"]

    released = mr.release_manifest(json.loads(json.dumps(source)))

    assert "onEnable" not in released["setup"]
    assert "onEnableTimeout" not in released["setup"]
    assert released["setup"]["configSchema"] == source["setup"]["configSchema"]
    assert json.loads(mr.release_manifest_bytes(source)) == released


def test_make_release_aborts_when_the_version_tag_is_on_another_commit():
    mr = load_make_release()
    api = _Api({f"v{VERSION}": "c" * 40})
    with pytest.raises(SystemExit, match="bump the version"):
        mr.tag_preflight(api, "o/r", VERSION, "d" * 40)
    assert all(m == "GET" for m, _ in api.calls)


@pytest.mark.parametrize(("tags", "want"), [({}, "create"), ({f"v{VERSION}": "d" * 40}, "exists")])
def test_make_release_tag_preflight_accepts_new_or_same_commit(tags, want):
    mr = load_make_release()
    assert mr.tag_preflight(_Api(tags), "o/r", VERSION, "d" * 40) == want


def test_make_release_checks_the_tag_before_any_write():
    """Structural: in main(), the tag preflight precedes the first POST."""
    src = (BIN / "make-release").read_text(encoding="utf-8")
    body = src[src.index("def main()"):src.index("def catalog_dry_run(")]
    assert body.index("tag_preflight(") < body.index('"POST"')


class _GitHubForMain:
    """The GitHub REST surface main() touches: origin/main at ``remote_tree``, no tags."""

    def __init__(self, mr, remote_tree: str) -> None:
        self.mr, self.remote_tree, self.writes = mr, remote_tree, []

    def __call__(self, req, timeout=0):
        import io

        class _R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return None

        method = req.get_method()
        path = req.full_url.removeprefix("https://api.github.com")
        if method != "GET":
            self.writes.append((method, path, json.loads(req.data) if req.data else None))
        if path.endswith("/git/ref/heads/main"):
            return _R(json.dumps({"object": {"sha": "a" * 40}}).encode())
        if path.endswith("/git/commits/" + "a" * 40):
            return _R(json.dumps({"sha": "a" * 40, "tree": {"sha": self.remote_tree}}).encode())
        if "/git/refs/tags/" in path or path.endswith("/git/refs/heads/release"):
            raise self.mr.urllib.error.HTTPError(req.full_url, 404, "nf", {}, io.BytesIO(b""))
        sha = {"blobs": "b", "trees": "t", "commits": "c"}.get(path.rsplit("/", 1)[-1], "")
        if method == "POST" and sha:
            return _R(json.dumps({"sha": sha * 40}).encode())
        if method == "POST" and path.endswith("/git/refs"):
            return _R(b"{}")
        raise SystemExit(f"test stops at {method} {path}")


LOCAL_TREE = "f" * 40


def _release_checkout(root: Path) -> Path:
    """A self-contained checkout for main(): app.json plus built bundles.

    The real ``frontend/dist`` and ``ui/dist`` are gitignored build output, so a
    CI checkout has none and main() would stop at "missing build output" before
    reaching the GitHub preflights this test exists to exercise.
    """
    (root / "app.json").write_text((BIN.parent / "app.json").read_text(encoding="utf-8"),
                                   encoding="utf-8")
    for rel, name in (("frontend/dist", "index.html"), ("ui/dist", "ui.js")):
        (root / rel).mkdir(parents=True)
        (root / rel / name).write_text(f"built {rel}\n", encoding="utf-8")
    return root


def _drive_main(monkeypatch, tmp_path: Path, remote_tree: str) -> tuple[list, str]:
    """Run main() against a fake GitHub whose origin/main tree is ``remote_tree``
    and a local checkout whose ``HEAD^{tree}`` is LOCAL_TREE. Returns the remote
    writes and the message main() exited with."""
    mr = load_make_release()
    gh = _GitHubForMain(mr, remote_tree)
    monkeypatch.setattr(mr, "REPO_DIR", _release_checkout(tmp_path))
    monkeypatch.setattr(mr.urllib.request, "urlopen", gh)
    monkeypatch.setattr(mr, "token", lambda: "t")
    monkeypatch.setattr(mr, "stage_and_scan", lambda *a, **k: None)
    monkeypatch.setattr(mr, "origin_slug", lambda: "o/r")
    local = {"HEAD": "9" * 40, "HEAD^{tree}": LOCAL_TREE}
    monkeypatch.setattr(mr, "git", lambda *a: local[a[-1]])
    monkeypatch.setattr(mr.subprocess, "run", lambda *a, **k: type("P", (), {"returncode": 0})())
    monkeypatch.setattr(sys, "argv", ["make-release", "--no-build", "--no-catalog"])
    with pytest.raises(SystemExit) as stop:
        mr.main()
    return gh.writes, str(stop.value)


def test_make_release_refuses_when_origin_main_lacks_the_local_source(monkeypatch, tmp_path):
    """Regression (verify-fixes, 3.4.0): with origin/main still on the previous
    release, main() used to warn, publish, and tag the OLD source as the new
    version. It must stop at the source preflight, before the first write."""
    writes, stop = _drive_main(monkeypatch, tmp_path, remote_tree="e" * 40)
    assert writes == []
    assert "does not contain the local source" in stop and "No remote write" in stop


def test_make_release_publishes_and_tags_when_the_trees_match(monkeypatch, tmp_path):
    """Control: origin/main holds the local source tree (pushed, or a parallel
    history), so main() passes both preflights, publishes every bundle file on
    the release branch and tags the version."""
    writes, stop = _drive_main(monkeypatch, tmp_path, remote_tree=LOCAL_TREE)
    assert "test stops at GET" in stop          # ran past the writes into verification
    blobs = [b for m, p, b in writes if p.endswith("/git/blobs")]
    assert len(blobs) == 3
    published = []
    for body in blobs:
        raw = base64.b64decode(body["content"])
        if raw.lstrip().startswith(b"{"):
            published.append(json.loads(raw))
    manifest = next(item for item in published if "setup" in item)
    assert "onEnable" not in manifest["setup"]
    assert "onEnableTimeout" not in manifest["setup"]
    refs = [b["ref"] for m, p, b in writes if p.endswith("/git/refs") and b]
    version = json.loads((BIN.parent / "app.json").read_text(encoding="utf-8"))["version"]
    assert refs == ["refs/heads/release", f"refs/tags/v{version}"]
