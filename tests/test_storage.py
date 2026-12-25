from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import hashlib
import json
import os
import sqlite3
import stat
from pathlib import Path

import pytest

from source_discovery.core.errors import IntegrityError, StorageError
from source_discovery.core.knowledge import KnowledgeBase
from source_discovery.core.models import (
    Candidate,
    EvidenceDraft,
    PriorityResult,
    Provenance,
    RunInfo,
    isoformat,
    parse_datetime,
    utcnow,
)
from source_discovery.core.plugin import PluginEnv
from source_discovery.discovery.engine import candidate_to_source
from source_discovery.evidence import base as evidence_base
from source_discovery.evidence import store as store_module
from source_discovery.evidence.base import make_evidence
from source_discovery.evidence.export import export_bagit, export_jsonl, export_warc
from source_discovery.evidence.store import LocalEvidenceStore
from source_discovery.storage.catalog import Catalog
from tests.helpers import label, result


@pytest.fixture
def store(tmp_path: Path):  # type: ignore[no-untyped-def]
    env = PluginEnv(knowledge=KnowledgeBase.builtin(), vars={}, profile_name="t", workspace=tmp_path)
    instance = LocalEvidenceStore({}, env=env)
    instance.open()
    yield instance
    instance.close()


@pytest.fixture
def catalog(tmp_path: Path):  # type: ignore[no-untyped-def]
    with Catalog(tmp_path / "catalog.sqlite") as instance:
        yield instance


def add_evidence(store: LocalEvidenceStore, run_id: str = "run-1", body: bytes = b"<html>hello</html>"):  # type: ignore[no-untyped-def]
    artifact = store.put_artifact(body, media_type="text/html", url="https://example.org/")
    draft = EvidenceDraft(
        kind="page",
        subject="https://example.org/",
        data={"status": 200, "quote": {"artifact": artifact.sha256, "excerpt": "hello"}},
        artifacts=[artifact],
    )
    evidence = make_evidence(draft, source_id="src1", probe="page", probe_version="1", run_id=run_id)
    store.add(evidence)
    return evidence, artifact


class TestEvidenceStore:
    def test_roundtrip_and_dedupe(self, store: LocalEvidenceStore) -> None:
        evidence, artifact = add_evidence(store)
        assert store.get(evidence.id) == evidence
        assert store.get_artifact(artifact.sha256) == b"<html>hello</html>"
        again = store.put_artifact(b"<html>hello</html>")
        assert again.sha256 == artifact.sha256
        assert len(list(store.iter_artifacts())) == 1
        assert store.latest("src1")["page"].id == evidence.id
        assert [e.id for e in store.history("src1", "page")] == [evidence.id]

    def test_blobs_are_content_addressed_and_compressed(self, store: LocalEvidenceStore) -> None:
        _, artifact = add_evidence(store)
        path = store._find_blob(artifact.sha256)
        assert path is not None
        assert path.suffix == ".gz"
        assert hashlib.sha256(gzip.decompress(path.read_bytes())).hexdigest() == artifact.sha256

    def test_an_artifact_is_on_disk_before_it_is_recorded(
        self, store: LocalEvidenceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Otherwise a power loss can leave a recorded artifact empty (the row is committed).
        events: list[str] = []
        fsync, replace = os.fsync, os.replace

        def record_fsync(fd: int) -> None:
            events.append("sync directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "sync file")
            fsync(fd)

        def record_replace(src: str, dst: Path) -> None:
            events.append("rename")
            replace(src, dst)

        monkeypatch.setattr(store_module.os, "fsync", record_fsync)
        monkeypatch.setattr(store_module.os, "replace", record_replace)
        store.put_artifact(b"page", media_type="text/html")
        assert events == ["sync file", "rename", "sync directory"]
        store.put_artifact(b"page", media_type="text/html")  # stored already
        assert events == ["sync file", "rename", "sync directory"]

    def test_verify_detects_tampering(self, store: LocalEvidenceStore) -> None:
        _evidence, artifact = add_evidence(store)
        root = store.seal_run("run-1")
        assert len(root) == 64
        assert store.verify().ok
        assert store.verify("run-1").to_dict()["evidence_checked"] == 1

        # tamper with a blob
        path = store._find_blob(artifact.sha256)
        assert path is not None
        path.write_bytes(gzip.compress(b"<html>changed</html>"))
        report = store.verify()
        assert not report.ok
        assert any("content hash mismatch" in p for p in report.problems)

    def test_verify_detects_record_changes(self, store: LocalEvidenceStore) -> None:
        evidence, _ = add_evidence(store)
        store.seal_run("run-1")
        record = json.loads(store.db.execute("SELECT record FROM evidence WHERE id = ?", (evidence.id,)).fetchone()[0])
        record["data"]["status"] = 500
        store.db.execute("UPDATE evidence SET record = ? WHERE id = ?", (json.dumps(record), evidence.id))
        problems = store.verify().problems
        assert any("digest mismatch" in p for p in problems)

    def test_verify_detects_added_evidence_after_seal(self, store: LocalEvidenceStore) -> None:
        add_evidence(store)
        store.seal_run("run-1")
        add_evidence(store, body=b"another")
        assert any("manifest root mismatch" in p for p in store.verify().problems)

    def test_damaged_blobs_are_reported_not_raised(self, store: LocalEvidenceStore) -> None:
        # A cut gzip stream raised EOFError and a damaged one zlib.error: the weekly check
        # stopped with a traceback at the first such blob, and exports failed with it.
        blobs = [add_evidence(store, body=f"<html>{i}</html>".encode() * 2000)[1] for i in range(3)]
        cut, damaged = (store._find_blob(a.sha256) for a in blobs[:2])
        assert cut is not None
        assert damaged is not None
        data = cut.read_bytes()
        cut.write_bytes(data[: len(data) // 2])
        data = damaged.read_bytes()
        damaged.write_bytes(data[:12] + b"\xff" * 30 + data[42:])
        report = store.verify()
        assert [p for p in report.problems if "unreadable" in p] == [
            f"artifact {a.sha256}: unreadable" for a in sorted(blobs[:2], key=lambda a: a.sha256)
        ]
        assert report.artifacts_checked == 3
        for artifact in blobs[:2]:
            with pytest.raises(IntegrityError, match="unreadable"):
                store.get_artifact(artifact.sha256)
        assert store.get_artifact(blobs[2].sha256).startswith(b"<html>2</html>")

    def test_evidence_is_read_a_page_at_a_time(
        self, store: LocalEvidenceStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # All records were read at once: about 2 GB for a year of 200 sources a day.
        monkeypatch.setattr(store_module, "_PAGE", 2)
        added = [add_evidence(store, run_id=f"run-{i % 2}", body=f"<p>{i}</p>".encode())[0].id for i in range(7)]
        assert [e.id for e in store.iter_evidence()] == added
        assert [e.id for e in store.iter_evidence("run-1")] == added[1::2]
        assert store.verify().evidence_checked == 7
        assert export_jsonl(store, store.root / "all.jsonl") == 7

    def test_latest_records_without_their_data(self, store: LocalEvidenceStore) -> None:
        add_evidence(store)
        full = store.latest("src1")
        light = store.latest_without_data("src1")
        assert full["page"].data
        assert light == {"page": full["page"].model_copy(update={"data": {}})}
        store._json = False  # an SQLite without its JSON functions: the data is read, then left out
        assert store.latest_without_data("src1") == light

    def test_missing_artifact(self, store: LocalEvidenceStore) -> None:
        _, artifact = add_evidence(store)
        path = store._find_blob(artifact.sha256)
        assert path is not None
        path.unlink()
        assert any("missing" in p for p in store.verify().problems)


class Clock:
    """A utcnow() that moves a second at each call, and further when told."""

    def __init__(self) -> None:
        self.now = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)

    def __call__(self) -> dt.datetime:
        self.now += dt.timedelta(seconds=1)
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    instance = Clock()
    monkeypatch.setattr(store_module, "utcnow", instance)  # when artifacts are stored and pruned
    monkeypatch.setattr(evidence_base, "utcnow", instance)  # when evidence is retrieved
    return instance


def verify_source(store: LocalEvidenceStore, source: str, run_id: str, **bodies: bytes) -> dict[str, str]:
    """A verification: its page cited as an artifact, robots.txt and a licence page in the data."""
    refs = {name: store.put_artifact(body) for name, body in bodies.items()}
    drafts = [
        EvidenceDraft(kind="page", subject=source, data={"status": 200}, artifacts=[refs["page"]]),
        EvidenceDraft(kind="robots", subject=source, data={"file": {"artifact": refs["robots"].sha256}}),
        EvidenceDraft(kind="license", subject=source, data={"quotes": [{"artifact": refs["licence"].sha256}]}),
    ]
    for draft in drafts:
        store.add(make_evidence(draft, source_id=source, probe=draft.kind, probe_version="1", run_id=run_id))
    store.seal_run(run_id)
    return {name: ref.sha256 for name, ref in refs.items()}


class TestArtifactRetention:
    # Raw artifacts were kept for ever: about 290 KB for each source verified, 21 GB a year at
    # 200 sources a day.
    def test_old_artifacts_that_nothing_current_cites_are_pruned(self, store: LocalEvidenceStore, clock: Clock) -> None:
        first = verify_source(store, "s1", "run-1", page=b"page 1", robots=b"robots", licence=b"licence")
        other = verify_source(store, "s2", "run-1", page=b"other", robots=b"other robots", licence=b"licence")
        response = store.put_artifact(b'{"results": []}').sha256  # a discovery response the catalog cites
        stray = store.put_artifact(b"a response that nothing cites").sha256
        again = store.put_artifact(b"a response fetched again").sha256
        clock.now += dt.timedelta(days=100)  # s1 is verified again: its page and licence changed
        second = verify_source(store, "s1", "run-2", page=b"page 2", robots=b"robots", licence=b"licence 2")
        store.put_artifact(b"a response fetched again")

        result = store.prune_artifacts(clock.now - dt.timedelta(days=90), also_keep={response})

        # Kept: what was stored again, s2's artifacts and the licence page it shares (its latest
        # evidence cites them), the response the catalog cites and s1's new ones.
        stored = {*first.values(), *other.values(), *second.values(), response, stray, again}
        assert {sha for sha in stored if not store.has_artifact(sha)} == {first["page"], stray}
        assert result["artifacts"] == 2
        assert result["bytes"] > 0
        integrity = store.verify()
        assert integrity.ok, integrity.problems  # the records and run manifests are all kept
        assert integrity.artifacts_pruned == 1  # s1's first page, which its first record cites
        assert len(list(store.iter_evidence())) == 9
        with pytest.raises(StorageError, match="pruned on 2026-04-11"):
            store.get_artifact(first["page"])

        # The same content stored again is back, and stays.
        assert store.put_artifact(b"page 1").sha256 == first["page"]
        assert store.get_artifact(first["page"]) == b"page 1"
        assert (store.artifact_info(first["page"]) or {})["pruned_at"] is None
        assert store.prune_artifacts(clock.now - dt.timedelta(days=90), also_keep={response}) == {
            "artifacts": 0,
            "bytes": 0,
        }
        assert store.verify().artifacts_pruned == 0

    def test_the_latest_record_of_each_kind_keeps_its_artifacts(self, store: LocalEvidenceStore, clock: Clock) -> None:
        # A probe that gave nothing at the latest verification: its last record is still read.
        first = verify_source(store, "s1", "run-1", page=b"page 1", robots=b"robots", licence=b"licence")
        clock.now += dt.timedelta(days=100)
        page = store.put_artifact(b"page 2")
        draft = EvidenceDraft(kind="page", subject="s1", artifacts=[page])
        store.add(make_evidence(draft, source_id="s1", probe="page", probe_version="1", run_id="run-2"))
        assert store.prune_artifacts(clock.now - dt.timedelta(days=90))["artifacts"] == 1
        assert not store.has_artifact(first["page"])
        assert store.has_artifact(first["robots"])
        assert store.has_artifact(first["licence"])
        assert store.has_artifact(page.sha256)

    def test_a_source_removed_from_the_catalog_keeps_nothing(self, store: LocalEvidenceStore, clock: Clock) -> None:
        kept = verify_source(store, "s1", "run-1", page=b"page 1", robots=b"robots 1", licence=b"licence 1")
        removed = verify_source(store, "s2", "run-1", page=b"page 2", robots=b"robots 2", licence=b"licence 2")
        clock.now += dt.timedelta(days=100)
        result = store.prune_artifacts(clock.now - dt.timedelta(days=90), sources={"s1"})
        assert result["artifacts"] == 3
        assert all(store.has_artifact(sha) for sha in kept.values())
        assert not any(store.has_artifact(sha) for sha in removed.values())
        assert store.verify().ok

    def test_an_artifact_pruned_while_it_is_read(
        self, store: LocalEvidenceStore, clock: Clock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # The weekly integrity check can overlap the daily run's prune: a blob found and then
        # deleted was "unreadable", and the export stopped.
        first = verify_source(store, "s1", "run-1", page=b"page 1", robots=b"robots", licence=b"licence")
        clock.now += dt.timedelta(days=100)
        second = verify_source(store, "s1", "run-2", page=b"page 2", robots=b"robots", licence=b"licence")
        found = store._find_blob(first["page"])
        assert store.prune_artifacts(clock.now - dt.timedelta(days=90))["artifacts"] == 1
        find = store._find_blob
        monkeypatch.setattr(store, "_find_blob", lambda sha: found if sha == first["page"] else find(sha))

        integrity = store.verify()
        assert integrity.ok, integrity.problems
        assert integrity.artifacts_pruned == 1
        with pytest.raises(StorageError, match="pruned on"):
            store.get_artifact(first["page"])
        export_bagit(store, tmp_path / "bag")
        exported = {path.name for path in (tmp_path / "bag" / "data" / "artifacts").iterdir()}
        assert exported == {second["page"]}

    def test_a_store_from_before_retention_is_upgraded(self, tmp_path: Path) -> None:
        old = tmp_path / "old"
        (old / "evidence").mkdir(parents=True)
        with contextlib.closing(sqlite3.connect(old / "evidence" / "evidence.sqlite")) as db, db:
            db.execute(
                "CREATE TABLE artifacts (sha256 TEXT PRIMARY KEY, size INTEGER NOT NULL, media_type TEXT,"
                " url TEXT, created_at TEXT NOT NULL)"
            )
            db.execute(
                "INSERT INTO artifacts VALUES (?, 3, NULL, NULL, '2020-01-01T00:00:00Z')",
                (hashlib.sha256(b"old").hexdigest(),),
            )
        env = PluginEnv(knowledge=KnowledgeBase.builtin(), vars={}, profile_name="t", workspace=old)
        store = LocalEvidenceStore({}, env=env)
        store.open()
        try:
            columns = {row[1] for row in store.db.execute("PRAGMA table_info(artifacts)")}
            assert {"seen_at", "pruned_at"} <= columns
            sha = hashlib.sha256(b"old").hexdigest()
            path = store._blob_path(sha)
            path.parent.mkdir(parents=True)
            path.write_bytes(gzip.compress(b"old"))
            size = path.stat().st_size
            recent = store.put_artifact(b"recent").sha256
            # An old row's age is that of its creation; the artifact stored now is too recent.
            assert store.prune_artifacts(utcnow() - dt.timedelta(days=90)) == {"artifacts": 1, "bytes": size}
            assert not store.has_artifact(sha)
            assert store.has_artifact(recent)
        finally:
            store.close()


class TestExports:
    def test_jsonl(self, store: LocalEvidenceStore, tmp_path: Path) -> None:
        add_evidence(store)
        output = tmp_path / "out.jsonl"
        assert export_jsonl(store, output) == 1
        record = json.loads(output.read_text().splitlines()[0])
        assert record["kind"] == "page"

    def test_bagit_manifest_is_valid(self, store: LocalEvidenceStore, tmp_path: Path) -> None:
        add_evidence(store)
        store.seal_run("run-1")
        bag = export_bagit(store, tmp_path / "bag", run_id="run-1")
        assert (bag / "bagit.txt").read_text().startswith("BagIt-Version: 1.0")
        entries = [line.split("  ", 1) for line in (bag / "manifest-sha256.txt").read_text().splitlines()]
        assert entries
        for digest, relative in entries:
            assert hashlib.sha256((bag / relative).read_bytes()).hexdigest() == digest
        for line in (bag / "tagmanifest-sha256.txt").read_text().splitlines():
            digest, name = line.split("  ", 1)
            assert hashlib.sha256((bag / name).read_bytes()).hexdigest() == digest
        oxum = next(line for line in (bag / "bag-info.txt").read_text().splitlines() if line.startswith("Payload"))
        total = sum((bag / rel).stat().st_size for _, rel in entries)
        assert oxum == f"Payload-Oxum: {total}.{len(entries)}"
        with pytest.raises(FileExistsError):
            export_bagit(store, bag)

    @pytest.mark.parametrize("name", ["evidence.warc", "evidence.warc.gz"])
    def test_warc_is_readable(self, store: LocalEvidenceStore, tmp_path: Path, name: str) -> None:
        warcio = pytest.importorskip("warcio.archiveiterator")
        add_evidence(store)
        output = export_warc(store, tmp_path / name)
        with output.open("rb") as handle:
            records = list(warcio.ArchiveIterator(handle, check_digests=True))
        types = [r.rec_type for r in records]
        assert types[0] == "warcinfo"
        assert "resource" in types
        assert "metadata" in types


class TestCatalog:
    def test_upsert_merges_provenance_and_claims(self, catalog: Catalog) -> None:
        first = candidate_to_source(
            Candidate(uri="https://Example.org", metadata={"license": "cc-by"}), discoverer_id="seeds"
        )
        source, created = catalog.upsert_source(first, Provenance(discoverer="seeds", plugin="seeds"))
        assert created
        second = candidate_to_source(
            Candidate(uri="https://example.org/", title="Example", metadata={"languages": ["tr"]}),
            discoverer_id="zenodo",
        )
        merged, created = catalog.upsert_source(second, Provenance(discoverer="zenodo", plugin="zenodo"))
        assert not created
        assert merged.id == source.id
        assert merged.title == "Example"
        assert set(merged.metadata["claims"]) == {"seeds", "zenodo"}
        assert {p.discoverer for p in catalog.discoveries(source.id)} == {"seeds", "zenodo"}
        assert catalog.count_sources() == 1
        assert catalog.known_hosts() == {"example.org"}

    def test_other_spellings_of_a_uri_are_one_source(self, catalog: Catalog) -> None:
        # Wikidata and DOAJ listed sites as both http:// and https://, and with and without
        # www.: each spelling became a source of its own, verified and reported twice.
        site, created = catalog.upsert_source(
            candidate_to_source(Candidate(uri="https://www.muze.gov.tr/", kind="website"), discoverer_id="seeds")
        )
        assert created
        for uri in ("http://www.muze.gov.tr", "https://muze.gov.tr/", "http://muze.gov.tr/"):
            stored, created = catalog.upsert_source(
                candidate_to_source(Candidate(uri=uri, title="Müzeler"), discoverer_id="wikidata"),
                Provenance(discoverer="wikidata", plugin="wikidata"),
            )
            assert not created, uri
            assert (stored.id, stored.uri) == (site.id, site.uri)
        assert catalog.get_source(site.id).title == "Müzeler"  # type: ignore[union-attr]
        assert set(catalog.get_source(site.id).metadata["claims"]) == {"seeds", "wikidata"}  # type: ignore[union-attr]
        # Below the root only the scheme is another spelling; other hosts and paths are not.
        record, _ = catalog.upsert_source(candidate_to_source(Candidate(uri="http://zenodo.org/records/1")))
        assert (
            catalog.upsert_source(candidate_to_source(Candidate(uri="https://zenodo.org/records/1")))[0].id == record.id
        )
        for uri in ("https://www.zenodo.org/records/1", "https://zenodo.org/records/2", "https://tr.muze.gov.tr/"):
            assert catalog.upsert_source(candidate_to_source(Candidate(uri=uri)))[1], uri
        assert catalog.count_sources() == 5

    def test_lookup_status_and_delete(self, catalog: Catalog) -> None:
        source, _ = catalog.upsert_source(candidate_to_source(Candidate(uri="https://example.org/")))
        assert catalog.get_source("https://example.org/") == catalog.get_source(source.id)
        catalog.update_source_status(source.id, status="verified", last_verified=utcnow(), title="Example")
        assert catalog.get_source(source.id).status == "verified"  # type: ignore[union-attr]
        assert catalog.status_counts() == {"verified": 1}
        assert [s.id for s in catalog.sources(status=["verified"])] == [source.id]
        assert catalog.sources(unverified_only=True) == []
        assert catalog.delete_source(source.id)
        assert catalog.get_source(source.id) is None

    def test_a_time_on_the_second_is_earlier_than_later_in_that_second(self, catalog: Catalog) -> None:
        # Times are compared as text, and Python wrote 12:00:00 without its fraction of zero:
        # "12:00:00Z" came after "12:00:00.500000Z", and a source verified at 12:00:00.000
        # was not "verified before" 12:00:00.500 (one time in a thousand; a flaky test).
        on_the_second = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=dt.timezone.utc)
        later = on_the_second + dt.timedelta(milliseconds=500)
        source, _ = catalog.upsert_source(candidate_to_source(Candidate(uri="https://example.org/")))
        catalog.update_source_status(source.id, status="verified", last_verified=on_the_second)
        assert [s.id for s in catalog.sources(verified_before=later)] == [source.id]
        assert catalog.sources(verified_before=on_the_second) == []
        assert isoformat(on_the_second) == "2026-01-01T12:00:00.000000Z"
        assert parse_datetime(isoformat(on_the_second)) == on_the_second

    def test_results_labels_priorities(self, catalog: Catalog) -> None:
        source, _ = catalog.upsert_source(candidate_to_source(Candidate(uri="https://example.org/")))
        catalog.save_results(source.id, [result("license", "pass", 1.0)], "run-1")
        catalog.save_labels(source.id, [label("sector", "kamu")], "run-1")
        catalog.save_priorities([PriorityResult(source_id=source.id, score=88.5, rank=1, tier="A")], "run-1")
        assert catalog.results(source.id)["license"].score == 1.0
        assert catalog.labels(source.id)["sector"].value == "kamu"
        assert catalog.priority(source.id).tier == "A"  # type: ignore[union-attr]
        assert list(catalog.priorities()) == [source.id]
        # results are replaced per run, not accumulated
        catalog.save_results(source.id, [result("quality", "warn", 0.5)], "run-2")
        assert set(catalog.results(source.id)) == {"quality"}

    def test_sources_by_id_a_batch_at_a_time(self, catalog: Catalog) -> None:
        # The stages after verification read the ids of every verified source, then the
        # sources a batch at a time: the sources of a large catalog do not fit in memory.
        ids = []
        for n in range(7):
            source, _ = catalog.upsert_source(candidate_to_source(Candidate(uri=f"https://example.org/{n}")))
            catalog.update_source_status(source.id, status="verified", last_verified=utcnow())
            ids.append(source.id)
        catalog.save_priorities(
            [
                PriorityResult(source_id=ids[0], score=95.0, excluded=True),
                PriorityResult(source_id=ids[1], score=90.0, tier="A"),
            ],
            "run-1",
        )
        for order in ("uri", "priority", "newest"):
            assert catalog.source_ids(status=["verified"], order=order) == [
                s.id for s in catalog.sources(status=["verified"], order=order)
            ]
        ranked = catalog.source_ids(status="verified")
        assert (ranked[0], ranked[-1]) == (ids[1], ids[0])  # excluded last, whatever its score
        assert catalog.source_ids(excluded=True) == [ids[0]]
        assert catalog.source_ids(excluded=False) == ranked[:-1]
        assert catalog.source_ids(limit=2) == ranked[:2]
        assert catalog.source_ids(status="new") == []

        catalog.delete_source(ids[3])
        backwards = ids[::-1]
        assert [s.id for s in catalog.iter_sources(backwards, batch=2)] == [i for i in backwards if i != ids[3]]
        assert list(catalog.iter_sources([])) == []

        assert catalog.priority_states(ids) == {ids[0]: (True, None), ids[1]: (False, "A")}
        catalog.save_priorities([PriorityResult(source_id=ids[5], score=90.0, tier="A")], "run-1")
        assert [p.source_id for p in catalog.best_priorities()] == sorted([ids[1], ids[5]])  # ties by id
        assert [p.source_id for p in catalog.best_priorities(min_score=95.0)] == []  # excluded: left out
        assert len(catalog.best_priorities(limit=1)) == 1
        catalog.set_ranks([(ids[1], 1), (ids[0], None), (ids[2], 5)])  # ids[2] has no priority
        assert [catalog.priority(i).rank for i in ids[:2]] == [None, 1]  # type: ignore[union-attr]
        assert catalog.priority(ids[2]) is None
        catalog.save_labels(ids[2], [label("sector", "kamu"), label("access", "open")], "run-1")
        catalog.save_labels(ids[4], [label("sector", "özel")], "run-1")
        assert catalog.label_names(ids) == ["access", "sector"]
        assert catalog.label_names(ids[4:]) == ["sector"]

    def test_runs(self, catalog: Catalog) -> None:
        run = RunInfo(id="r1", started_at=utcnow(), stages=["discover"], profile="default")
        catalog.save_run(run)
        run.status = "completed"
        catalog.save_run(run)
        assert catalog.get_run("r1").status == "completed"  # type: ignore[union-attr]
        assert [r.id for r in catalog.runs()] == ["r1"]

    def test_database_is_plain_sqlite(self, catalog: Catalog, tmp_path: Path) -> None:
        catalog.upsert_source(candidate_to_source(Candidate(uri="https://example.org/")))
        with contextlib.closing(sqlite3.connect(tmp_path / "catalog.sqlite")) as connection:
            assert connection.execute("SELECT count(*) FROM sources").fetchone()[0] == 1
