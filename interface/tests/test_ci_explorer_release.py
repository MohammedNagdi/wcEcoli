"""Exercise the production release boundaries without calling a real service."""

import json
from types import SimpleNamespace

import pytest

import ci_explorer_release as release


PARENT = "a" * 40
OLD = {"bytes": 1, "sha256": "b" * 64}
NEW = {"bytes": 2, "sha256": "c" * 64}


def test_rehearsal_requires_identical_files_and_preserves_hub_metadata():
    before = {"README.md": OLD, ".gitattributes": OLD}
    plan = release.build_plan({"mode": "rehearsal"}, PARENT, before, {"README.md": OLD})
    assert plan["no_update_required"]
    assert plan["before_sha256"] == plan["after_sha256"]
    with pytest.raises(release.ReleaseError, match="identical"):
        release.build_plan({"mode": "rehearsal"}, PARENT, before, {"README.md": NEW})


def test_plan_lists_exact_inverse_and_disallows_forward_deletion():
    before = {"README.md": OLD}
    after = {"README.md": NEW, "Dockerfile": NEW}
    plan = release.build_plan({"mode": "active"}, PARENT, before, after)
    assert plan["forward"] == {"add": ["Dockerfile"], "replace": ["README.md"]}
    assert plan["rollback"] == {"replace": ["README.md"], "remove": ["Dockerfile"]}
    with pytest.raises(release.ReleaseError, match="would delete"):
        release.build_plan({"mode": "active"}, PARENT, before, {"Dockerfile": NEW})


@pytest.mark.parametrize(("status", "write"), [(200, False), (403, True), (500, False)])
def test_scope_probe_fails_closed(monkeypatch, status, write):
    monkeypatch.setattr(release, "request_status", lambda *_: status)
    with pytest.raises(release.ReleaseError, match="expected repository write"):
        release.verify_space_scope("fixture", write=write)


def test_confirmation_reads_space_history_with_the_settings_credential():
    def history(repo, *, repo_type, revision, token):
        assert (repo, repo_type, revision, token) == (release.SPACE, "space", PARENT, "reader")
        return [PARENT]

    hub = object.__new__(release.Hub)
    hub.api = SimpleNamespace(token="writer", list_repo_commits=history)
    hub.settings_token = "reader"
    assert hub.history(PARENT) == [PARENT]


def test_promotion_rejects_fork_and_reused_package_attempt():
    env = {
        "GITHUB_REPOSITORY": release.REPOSITORY, "GITHUB_REF": "refs/heads/platform",
        "GITHUB_EVENT_NAME": "push", "GITHUB_SHA": PARENT, "GITHUB_RUN_ID": "100",
        "GITHUB_RUN_ATTEMPT": "2", "PACKAGE_ATTEMPT": "2", "RELEASE_MODE": "active",
    }
    assert release.ci_context(env)["run_attempt"] == "2"
    with pytest.raises(release.ReleaseError, match="platform push"):
        release.ci_context({**env, "GITHUB_REPOSITORY": "another/wcEcoli"})
    with pytest.raises(release.ReleaseError, match="same attempt"):
        release.ci_context({**env, "PACKAGE_ATTEMPT": "1"})


@pytest.mark.parametrize("package_attempt", ["1", "2"], ids=["partial-rerun", "full-rerun"])
def test_production_reruns_stop_before_loading_artifacts(package_attempt, tmp_path):
    env = {"PACKAGE_ATTEMPT": package_attempt}
    with pytest.raises(release.ReleaseError, match="first attempt of a new platform push"):
        release.deploy(SimpleNamespace(), env, {"run_attempt": "2"}, tmp_path)


@pytest.mark.parametrize(("change", "error"), [
    (None, None),
    ("digest", "Release plan differs"),
    ("verification", "Release plan differs"),
    ("artifact", "Invalid release plan artifact"),
    ("tip", "no longer the tip"),
    ("parent", "Space changed"),
    ("inventory", "operations differ"),
])
def test_native_gate_release_still_checks_the_reviewed_plan(tmp_path, monkeypatch, change, error):
    context = {"run_attempt": "1", "run_id": "100", "mode": "active", "source_revision": PARENT}
    descriptor = release.portable.descriptor()
    identity = {**context, "package_artifact_id": "10", "verification_artifact_id": "11",
                "dataset": descriptor["dataset"], "space": descriptor["space"]}
    before, after = {"README.md": OLD}, {"README.md": NEW}
    plan = release.build_plan(identity, PARENT, before, after)
    if change == "verification":
        plan["verification_artifact_id"] = "99"
    args = SimpleNamespace(archive=None, report=None, plan=tmp_path / "plan.json", receipt=tmp_path / "receipt.json")
    release.portable.save(args.plan, plan)
    env = {"PLAN_SHA256": "0" * 64 if change == "digest" else release.portable.fingerprint(plan),
           "PLAN_ID": "11" if change == "artifact" else "12", "HF_SPACE_SETTINGS_READ_TOKEN": "reader"}
    monkeypatch.setattr(release, "candidate", lambda *args: (identity, after))

    def github_json(endpoint, env):
        assert endpoint == "git/ref/heads/platform"
        return {"object": {"sha": "0" * 40 if change == "tip" else PARENT}}

    monkeypatch.setattr(release, "github_json", github_json)
    monkeypatch.setattr(release, "mint_repo_token", lambda *args: "writer")
    monkeypatch.setattr(release, "mint_dataset_token", lambda *args: "reader")
    monkeypatch.setattr(release, "verify_space_scope", lambda *args, **kwargs: None)
    hub = SimpleNamespace(settings=lambda: ("0" * 40 if change == "parent" else PARENT, None),
                          inventory=lambda _: {"README.md": {**OLD, "bytes": 3}} if change == "inventory" else before)
    monkeypatch.setattr(release, "Hub", lambda *args, **kwargs: hub)
    writes = []
    monkeypatch.setattr(release, "deploy_release", lambda *args: writes.append(args[1]))
    if error:
        with pytest.raises(release.ReleaseError, match=error):
            release.deploy(args, env, context, tmp_path)
        assert writes == []
    else:
        release.deploy(args, env, context, tmp_path)
        assert writes == [plan]
        receipt = json.loads(args.receipt.read_text())
        assert receipt["plan_sha256"] == env["PLAN_SHA256"]
        assert receipt["events"] == [{"phase": "approved"}]


@pytest.fixture
def disposable_space(tmp_path):
    """A real Git repository with the same parent-guarded write contract as Hub."""
    import subprocess
    from types import SimpleNamespace

    root = tmp_path / "remote"
    root.mkdir()

    class GitSpace:
        commits = 0
        lose_response = False

        def git(self, *args):
            return subprocess.run(
                ["git", "-C", str(root), *args], check=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            ).stdout.strip()

        def settings(self):
            return self.git("rev-parse", "HEAD"), None

        def inventory(self, revision):
            from hashlib import sha256

            result = {}
            for name in self.git("ls-tree", "-r", "--name-only", revision).splitlines():
                content = self.git("show", f"{revision}:{name}").encode()
                result[name] = {"bytes": len(content), "sha256": sha256(content).hexdigest()}
            return result

        def baseline_file(self, revision, name):
            path = tmp_path / "baseline"
            path.write_text(self.git("show", f"{revision}:{name}"))
            return path

        def history(self, revision):
            return [
                SimpleNamespace(commit_id=sha, title=title)
                for sha, title in (line.split("\t", 1) for line in
                                   self.git("log", "--format=%H%x09%s", revision).splitlines())
            ]

        def commit(self, parent, files, remove, title):
            assert self.settings()[0] == parent
            self.commits += 1
            for name, path in files.items():
                (root / name).write_bytes(path.read_bytes())
            for name in remove:
                (root / name).unlink()
            self.git("add", "-A")
            self.git("commit", "-m", title)
            if self.lose_response:
                self.lose_response = False
                raise OSError("response lost after committing")
            return self.settings()[0]

    hub = GitSpace()
    hub.git("init", "-q")
    hub.git("config", "user.email", "fixture@example.invalid")
    hub.git("config", "user.name", "Fixture")
    (root / "README.md").write_text("before")
    hub.git("add", "README.md")
    hub.git("commit", "-m", "Baseline")
    return hub


@pytest.mark.parametrize("outcome", [
    "accepted", "lost_response", "delayed_history", "history_forbidden", "wrong_inventory",
    "rolled_back", "ambiguous", "drift", "stale",
])
def test_deploy_and_restore_on_disposable_space(tmp_path, disposable_space, outcome, monkeypatch):
    hub = disposable_space
    parent, _ = hub.settings()
    before = hub.inventory(parent)
    bundle = tmp_path / "bundle"
    (bundle / "space").mkdir(parents=True)
    (bundle / "space" / "README.md").write_text("after")
    (bundle / "space" / "Dockerfile").write_text("new file")
    after = release.portable.host.inventory(bundle / "space")
    plan = release.build_plan({"mode": "active"}, parent, before, after)
    digest = release.portable.fingerprint(plan)
    events = []
    history_calls = []
    history = hub.history
    inventory = hub.inventory

    def read_history(revision):
        history_calls.append(revision)
        if len(history_calls) == 1 and outcome in {"delayed_history", "history_forbidden"}:
            status = 404 if outcome == "delayed_history" else 403
            error = RuntimeError("private Hub request diagnostic")
            error.response = SimpleNamespace(status_code=status)
            raise release.HubReadError("Space commit history", error)
        return history(revision)

    monkeypatch.setattr(hub, "history", read_history)
    monkeypatch.setattr(release.time, "sleep", lambda _: None)
    if outcome == "wrong_inventory":
        monkeypatch.setattr(hub, "inventory", lambda revision: {} if revision != parent else inventory(revision))

    def journal(phase, **details):
        events.append((phase, details))

    def head_check():
        if outcome == "stale":
            raise release.ReleaseError("Stale platform source")

    def accept(revision, *, assistant):
        assert assistant is (hub.commits == 1)
        if revision != parent and hub.commits == 1:
            if outcome == "rolled_back":
                raise release.Regression("Known application failure")
            if outcome == "drift":
                hub.git("commit", "--allow-empty", "-m", "Unrelated commit")
                raise release.Regression("Known application failure")
            if outcome == "ambiguous":
                raise release.ReleaseError("Upstream outage")
        return 3

    if outcome in {"rolled_back", "ambiguous", "drift", "stale", "history_forbidden", "wrong_inventory"}:
        with pytest.raises(release.ReleaseError):
            release.deploy_release(hub, plan, digest, bundle, before, journal, accept, head_check)
    else:
        hub.lose_response = outcome == "lost_response"
        release.deploy_release(hub, plan, digest, bundle, before, journal, accept, head_check)
    if outcome == "rolled_back":
        assert hub.commits == 2
        assert hub.inventory(hub.settings()[0]) == before
        assert events[-1][0] == "rolled_back"
    elif outcome == "stale":
        assert hub.commits == 0
        assert hub.settings()[0] == parent
    else:
        assert hub.commits == 1
        assert inventory(hub.settings()[0]) == after
        if outcome in {"accepted", "lost_response", "delayed_history"}:
            assert events[-1][0] == "accepted"
    if outcome == "delayed_history":
        assert len(history_calls) == 2
    elif outcome in {"history_forbidden", "wrong_inventory"}:
        assert len(history_calls) == 1
        assert events[-1][0] == "write_pending"


def test_candidate_requires_science_proof_bound_to_artifact_and_attempt(tmp_path, monkeypatch):
    import json

    fingerprint = "d" * 64
    archive_digest = "e" * 64
    env = {
        "CANDIDATE_ID": "12", "VERIFICATION_ID": "13",
        "CANDIDATE_SHA256": archive_digest, "CANDIDATE_FINGERPRINT": fingerprint,
    }
    context = {"source_revision": PARENT, "run_id": "10", "run_attempt": "1", "mode": "active"}
    descriptor = release.portable.descriptor()
    dataset = descriptor["dataset"]
    report = tmp_path / "verified.json"
    evidence = {
        "schema_version": "explorer-ci-verification-v1",
        "source_revision": PARENT,
        "workflow_run_id": "10",
        "workflow_run_attempt": "1",
        "package_artifact_id": "12",
        "archive_sha256": archive_digest,
        "source_sha256": fingerprint,
        "dataset_revision": dataset["revision"],
        "manifest_sha256": dataset["manifest_sha256"],
        "build_and_startup_passed": True,
        "strict_dataset_validation_passed": True,
        "isolation_passed": True,
        "scientific_checks_passed": 48,
        "scientific_comparisons_passed": 3948,
        "browser_tests_passed": 59,
    }
    monkeypatch.setattr(release, "unpack", lambda *args: {
        "release": descriptor, "space_inventory": {"README.md": NEW},
    })
    report.write_text(json.dumps(evidence))
    identity, _ = release.candidate(env, context, tmp_path / "archive", report, tmp_path / "bundle")
    assert identity["verification_artifact_id"] == "13"
    for wrong in (
        {"workflow_run_attempt": "2"}, {"package_artifact_id": "123"},
        {"dataset_revision": "main"}, {"scientific_comparisons_passed": 3947},
    ):
        report.write_text(json.dumps({**evidence, **wrong}))
        with pytest.raises(release.ReleaseError, match="Scientific verification"):
            release.candidate(env, context, tmp_path / "archive", report, tmp_path / "bundle")


def test_rehearsal_accepts_hosted_baseline_without_writing(tmp_path, disposable_space):
    hub = disposable_space
    parent = hub.settings()[0]
    before = hub.inventory(parent)
    plan = release.build_plan({"mode": "rehearsal"}, parent, before, before)
    events = []
    visited = []

    def accept(revision, *, assistant):
        assert assistant is False
        visited.append(revision)
        return 3

    release.deploy_release(
        hub, plan, "plan-digest", tmp_path, before,
        lambda phase, **details: events.append((phase, details)), accept, lambda: None,
    )
    assert hub.commits == 0
    assert hub.settings()[0] == parent
    assert visited == [parent]
    assert events == [("rehearsal_passed", {"space_revision": parent, "hosted_browser_checks": 3})]


@pytest.mark.parametrize("approved", [False, True])
def test_runtime_variables_are_checked_only_after_production_approval(monkeypatch, approved):
    from types import SimpleNamespace

    class RepositoryNotFoundError(Exception):
        response = SimpleNamespace(status_code=401)

    descriptor = release.portable.descriptor()
    dataset = descriptor["dataset"]

    def read_variables(space, *, token):
        assert space == release.SPACE
        assert token == "settings-reader"
        raise RepositoryNotFoundError("response contains a private request diagnostic")

    hub = object.__new__(release.Hub)
    hub.descriptor = descriptor
    hub.settings_token = "settings-reader" if approved else None
    hub.issued_at = release.time.monotonic()
    runtime = SimpleNamespace(hardware=descriptor["space"]["hardware"])
    hub.api = SimpleNamespace(
        repo_info=lambda *args, **kwargs: SimpleNamespace(
            sha=PARENT, visibility=descriptor["space"]["visibility"], runtime=runtime,
        ),
        get_space_variables=read_variables,
    )
    hub.dataset_api = SimpleNamespace(
        repo_info=lambda *args, **kwargs: SimpleNamespace(sha=dataset["revision"], private=True)
    )
    if approved:
        with pytest.raises(
            release.ReleaseError, match=r"^Hugging Face Space runtime variables failed \(HTTP 401\)$"
        ):
            hub.settings()
    else:
        assert hub.settings() == (PARENT, runtime)


@pytest.mark.parametrize(("approved", "hardware"), [
    (False, None), (False, "cpu-upgrade"), (True, None),
])
def test_missing_space_runtime_is_deferred_but_wrong_hardware_blocks(approved, hardware):
    from types import SimpleNamespace

    hub = object.__new__(release.Hub)
    hub.descriptor = release.portable.descriptor()
    hub.settings_token = "settings-reader" if approved else None
    hub.issued_at = release.time.monotonic()
    hub.api = SimpleNamespace(
        repo_info=lambda *args, **kwargs: SimpleNamespace(
            sha=PARENT, visibility="protected",
            runtime=SimpleNamespace(hardware=hardware) if hardware else None,
        ),
        get_space_runtime=lambda _space: None,
    )
    hub.dataset_api = SimpleNamespace(
        repo_info=lambda *args, **kwargs: SimpleNamespace(
            sha=hub.descriptor["dataset"]["revision"], private=True,
        )
    )
    if not approved and hardware is None:
        assert hub.settings() == (PARENT, None)
    else:
        with pytest.raises(release.ReleaseError, match="visibility, hardware, or private Dataset pin differs"):
            hub.settings()


@pytest.mark.parametrize("enabled", [False, True])
def test_hosted_contract_requires_exact_assistant_capability(monkeypatch, enabled):
    from io import StringIO

    manifest = {"campaign_sha256": "campaign", "provenance": {
        "prepared_model_sha256": "model", "simulation_source_sha256": "source",
    }}
    health = {"status": "ok", "read_only": True, "scope": "full", "synthetic": False}
    caps = {
        "schema_version": "explorer-capabilities-v1", "mode": "explorer", "read_only": True,
        "execution": False, "shared_persistence": False, "assistant": enabled, "training": False,
        "browser_drafts": True, "references_available": True,
        "campaign_sha256": "campaign", "reference_sha256": "refs",
        "model_sha256": "model", "source_sha256": "source",
        "molecular_views": ["mRNA", "protein", "reaction_flux", "exchange_flux"],
    }
    monkeypatch.setattr(release, "urlopen", lambda url, timeout: StringIO(
        json.dumps(health if url.endswith("/health") else caps)))
    monkeypatch.setattr(release, "request_status", lambda url, data=None: 405 if data else 401)
    release.hosted_contract(PARENT, manifest, "refs", assistant=enabled)
    with pytest.raises(release.Regression, match="assistant"):
        release.hosted_contract(PARENT, manifest, "refs", assistant=not enabled)
    with pytest.raises(release.Regression, match="reference_sha256"):
        release.hosted_contract(PARENT, manifest, "wrong", assistant=enabled)
