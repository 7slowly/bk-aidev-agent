"""用确定性枚举检查检索、分页与血缘不变量。"""

from dataclasses import asdict
from datetime import datetime, timezone
from itertools import permutations, product
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from aidev_memory_engine.adapters.vectors import InMemoryVectorStore
from aidev_memory_engine.domain.enums import RelationType
from aidev_memory_engine.domain.exceptions import ValidationError
from aidev_memory_engine.domain.models import (
    CatalogSnapshot,
    MemoryRelationEdge,
    MemoryScope,
    ScopedTarget,
    ScopeMaintenanceState,
    VectorDocument,
)
from aidev_memory_engine.domain.visibility import filter_readable_items, is_record_readable
from aidev_memory_engine.governance.maintenance import MemoryGovernanceService
from aidev_memory_engine.retrieval.byte_budget import json_bytes
from aidev_memory_engine.retrieval.catalog_tree import (
    attach_unassigned_groups,
    extract_catalog_tree,
    merge_scope_catalogs,
    page_members,
)
from aidev_memory_engine.retrieval.fusion import fuse_results
from aidev_memory_engine.retrieval.query import MemoryQueryService


def test_generated_scope_prefixes_never_hide_a_topic():
    tree = {"domains": [{"domain_id": "d", "topic_ids": ["t"]}], "topics": [{"domain_id": "d", "topic_id": "t"}]}
    for labels in product(("p", "p1", "p2"), repeat=3):
        targets = [ScopedTarget.of(tenant_id="t", namespace=str(i), node_prefix=name) for i, name in enumerate(labels)]
        snapshots = [
            CatalogSnapshot("t", t.namespace, "", t.scope_key, 1, tree, "", "1", datetime.now(timezone.utc))
            for t in targets
        ]
        _, domains, topics, _ = extract_catalog_tree(snapshots=snapshots, ordered_targets=targets)
        assert len(domains) == len(topics) == len(targets), labels
        for domain in domains.values():
            assert topics[domain["topic_ids"][0]]["scope_key"] == domain["scope_key"]


def test_context_and_browse_use_identical_ids_even_for_empty_snapshots():
    targets = [ScopedTarget.of(tenant_id="t", namespace=ns) for ns in "abc"]
    for active in product((False, True), repeat=3):
        snapshots = [
            CatalogSnapshot(
                "t",
                t.namespace,
                "",
                t.scope_key,
                1,
                {"domains": [{"domain_id": "d"}]} if full else {},
                "",
                "1",
                datetime.now(timezone.utc),
            )
            for t, full in zip(targets, active)
        ]
        args = dict(snapshots=snapshots, ordered_targets=targets)
        _, nodes, _, _, _ = merge_scope_catalogs(**args, budget_bytes=8000)
        _, domains, _, _ = extract_catalog_tree(**args)
        assert [(n["node_id"], n["scope_key"]) for n in nodes] == [(k, d["scope_key"]) for k, d in domains.items()]


def test_unassigned_topics_keep_each_library_and_user_separate():
    targets = tuple(ScopedTarget.of(tenant_id="t", namespace=ns, user_id=u) for ns, u in product("ab", ("", "alice")))
    scope = MemoryScope(tenant_id="t", actor_id="alice", user_id="alice", read_scopes=targets)
    records = [
        SimpleNamespace(scope_key=t.scope_key, namespace=t.namespace, memory_id=str(i), memory_type=kind)
        for i, (t, kind) in enumerate(product(targets, ("fact", "user_profile")))
    ]
    for order in (records, records[::-1]):
        domains, topics = {}, {}
        attach_unassigned_groups(scope=scope, domains_map=domains, topics_map=topics, unassigned_records=order)
        assert len(domains) == len(topics) == len(records)
        for topic in topics.values():
            domain = domains[topic["domain_id"]]
            (mid,) = topic["memory_ids"]
            assert domain["scope_key"] == topic["scope_key"] == records[int(mid)].scope_key


def _queries(reader, store=None):
    return MemoryQueryService(
        record_reader=reader, record_writer=None, governance_store=store, vector_store=None, embedding_provider=None
    )


def test_read_and_preview_are_prefixes_without_repeated_whitespace_or_characters():
    target = ScopedTarget.of(tenant_id="t", namespace="lib:a")
    scope = MemoryScope(tenant_id="t", actor_id="alice", read_scopes=(target,))
    tree = {"topics": [{"topic_id": "t", "memory_ids": ["a"]}]}
    snap = CatalogSnapshot("t", target.namespace, "", target.scope_key, 1, tree, "", "1", datetime.now(timezone.utc))
    reader = SimpleNamespace(get_active_by_ids=lambda **kwargs: [record])
    service = _queries(reader, SimpleNamespace(get_catalogs_by_scope_keys=lambda **kwargs: [snap]))
    for prefix, budget in product(("", "  ", "\n\t"), (640, 1024, 8000)):
        text = prefix + '发版"✅"\\' * 60
        record = SimpleNamespace(
            tenant_id="t",
            scope_key=target.scope_key,
            namespace=target.namespace,
            user_id="",
            memory_id="a",
            memory_type="experience",
            layer="source",
            summary=text,
            details=text,
            conditions=text,
            has_details=True,
        )
        (row,) = service.read_records(scope, memory_ids=["a", "a"], max_bytes=budget, count_as_access=False)
        assert all(text.startswith(part) for part in (row.content, row.details, row.conditions))
        page = service.browse_catalog(scope, node_id="t", max_bytes=budget)
        preview = page.sections[0]["items"][0]["preview"]
        assert text.startswith(preview)
        assert json_bytes(asdict(page)) <= budget
        assert json_bytes({"items": [asdict(row)]}) <= budget
        if budget == 8000:
            assert preview == row.content == row.details == row.conditions == text
            assert not row.truncated and not page.truncated
            complete = json_bytes({"items": [asdict(row)]})
            (shorter,) = service.read_records(scope, memory_ids=["a"], max_bytes=complete - 1, count_as_access=False)
            assert shorter.truncated and json_bytes({"items": [asdict(shorter)]}) < complete


def test_browse_budget_must_cover_even_an_empty_page():
    target = ScopedTarget.of(tenant_id="t", namespace="lib:a")
    for targets in ((), (target,)):
        scope = MemoryScope(tenant_id="t", actor_id="alice", read_scopes=targets, team_write_targets=(target,))
        reader = _queries(None, SimpleNamespace(get_catalogs_by_scope_keys=lambda **kwargs: []) if targets else None)
        page = reader.browse_catalog(scope)
        if not targets:
            assert reader.browse_catalog(scope, node_id="d") == page
        minimum = json_bytes(asdict(page))
        assert reader.browse_catalog(scope, max_bytes=minimum) == page
        for budget in (128, minimum - 1):
            with pytest.raises(ValidationError, match="max_bytes"):
                reader.browse_catalog(scope, max_bytes=budget)


def test_browse_cursor_continues_after_actual_rows_even_when_some_records_disappear():
    target = ScopedTarget.of(tenant_id="t", namespace="lib:a")
    scope = MemoryScope(tenant_id="t", actor_id="alice", read_scopes=(target,))
    ids = [str(i) for i in range(42)]
    tree = {"topics": [{"topic_id": "t", "memory_ids": ids}]}
    snap = CatalogSnapshot(
        "t", target.namespace, "", target.scope_key, 1, tree, "", "1", datetime.now(timezone.utc), "s"
    )
    rows = {
        mid: SimpleNamespace(
            memory_id=mid,
            tenant_id="t",
            scope_key=target.scope_key,
            namespace=target.namespace,
            memory_type="fact",
            layer="source",
            summary="发版" * 30,
            has_details=False,
        )
        for mid in ids
        if mid not in ("1", "9", "18")
    }
    reader = SimpleNamespace(get_active_by_ids=lambda memory_ids, **kw: [rows[m] for m in memory_ids if m in rows])
    service = _queries(reader, SimpleNamespace(get_catalogs_by_scope_keys=lambda **kw: [snap]))
    for budget in (1024, 1600, 8000):
        seen, cursor = [], ""
        for i in range(len(ids)):
            page = service.browse_catalog(scope, node_id="t", page_size=(20, 7)[i % 2], cursor=cursor, max_bytes=budget)
            assert page.page == i + 1 and not page.stale_snapshot
            assert json_bytes(asdict(page)) <= budget
            seen.extend(item["memory_id"] for section in page.sections for item in section["items"])
            cursor = page.next_cursor
            assert bool(cursor) == page.has_more
            if not cursor:
                break
        assert seen == list(rows) and not cursor


def test_multi_library_cursor_fits_the_request_and_detects_changes():
    targets = tuple(ScopedTarget.of(tenant_id="t", namespace=str(i)) for i in range(16))
    scope = MemoryScope(tenant_id="t", actor_id="alice", read_scopes=targets)
    snaps = [
        CatalogSnapshot(
            "t",
            t.namespace,
            "",
            t.scope_key,
            1,
            {"domains": [{"domain_id": "d"}]},
            "",
            "1",
            datetime.now(timezone.utc),
            f"snap_{i:032d}",
        )
        for i, t in enumerate(targets)
    ]
    service = _queries(None, SimpleNamespace(get_catalogs_by_scope_keys=lambda **kw: snaps))
    cursor = service.browse_catalog(scope, page_size=1).next_cursor
    assert 0 < len(cursor) <= 256
    assert not service.browse_catalog(scope, cursor=cursor).stale_snapshot
    snaps.pop()
    assert service.browse_catalog(scope, cursor=cursor).stale_snapshot


def test_round_robin_pages_equal_slices_of_the_full_sequence():
    for sizes in product(range(4), repeat=3):
        groups = [(str(i), list("abc"[:n])) for i, n in enumerate(sizes)]
        ordered = [(key, members[i]) for i in range(3) for key, members in groups if i < len(members)]
        for offset, limit in product(range(11), (0, 1, 2, 5)):
            assert page_members(groups, offset, limit) == ordered[offset : offset + limit]
            assert (
                page_members(groups[:1], offset, limit)
                == [(key, m) for key, m in ordered if key == "0"][offset : offset + limit]
            )


def test_scalar_and_batch_visibility_agree_and_preserve_order():
    targets = tuple(ScopedTarget.of(tenant_id="t", namespace="lib", user_id=name) for name in ("alice", "", "bob"))
    rows = [SimpleNamespace(tenant_id=name, scope_key=t.scope_key) for name, t in product(("t", "u"), targets)]
    for reads in (targets[:1], targets[1:2], targets[:2], targets[1::-1]):
        scope = MemoryScope(tenant_id="t", user_id="alice", actor_id="alice", read_scopes=reads)
        expected = [r for r in rows if r.tenant_id == "t" and r.scope_key in {t.scope_key for t in reads}]
        assert filter_readable_items(iter(rows), scope) == expected == [r for r in rows if is_record_readable(r, scope)]


def test_idle_governance_only_loads_one_snapshot():
    for state in (None, ScopeMaintenanceState("t", "lib:a", "", "s", ready_source_ids=("a",))):
        store = Mock()
        store.get_scope_state.return_value = state
        service = MemoryGovernanceService(
            governance_store=store, owner_lock=None, behavior_reviewer=None, catalog_dream_runner=None
        )
        assert service.drain_scope(tenant_id="t", scope_key="s")["steps"] == []
        store.get_scope_state.assert_called_once_with(scope_key="s")
        store.save_scope_state.assert_not_called()


def test_filtered_search_matches_manually_selected_documents():
    local = InMemoryVectorStore()
    documents = []
    for i in range(10):
        doc = VectorDocument(
            str(i),
            "s",
            "t",
            "lib",
            "u",
            "fact" if i % 2 else "experience",
            "source",
            "评审 abc " + str(i),
            2,
            [1.0, float(i)],
        )
        local.upsert(doc)
        documents.append(doc)
    for ids, types, channel, query in product(
        (None, [], ["1", "1", "7", "3", "missing"]), ([], ["fact"]), ("bm25", "dense", "hybrid"), ("评审 abc", "")
    ):
        args = dict(
            scope_keys=["s"],
            channel=channel,
            query=query,
            query_embedding=[1.0, 2.0],
        )
        expected = InMemoryVectorStore()
        for doc in documents:
            if (ids is None or doc.memory_id in ids) and (not types or doc.memory_type in types):
                expected.upsert(doc)
        hits = local.search(memory_ids=ids, memory_types=types, **args)
        assert hits == expected.search(**args)
        assert ids is None or all(hit.memory_id in ids for hit in hits)
        assert len(hits) == len({hit.memory_id for hit in hits})


def test_fusion_is_order_independent_bounded_and_keeps_exact_routes():
    for scores in product(({}, {"a": 0.25}, {"a": 0.5, "b": 0.5}, {"b": 1.0, "c": 0.25}), repeat=2):
        dense, lexical = scores
        expected = fuse_results(dense_scores=dense, bm25_scores=lexical, top_k=10)
        assert {h.memory_id for h in expected} == dense.keys() | lexical.keys()
        for hit in expected:
            assert 0 <= hit.relevance_score <= 1
            assert ("global_dense" in hit.route_sources) == (hit.memory_id in dense)
            assert ("global_bm25" in hit.route_sources) == (hit.memory_id in lexical)
        for k in range(5):
            assert (
                fuse_results(dense_scores=dict(reversed(dense.items())), bm25_scores=lexical, top_k=k) == expected[:k]
            )


def test_lineage_cycles_terminate_without_duplicates():
    target = ScopedTarget.of(tenant_id="t", namespace="main")
    scope = MemoryScope(tenant_id="t", actor_id="alice", read_scopes=(target,))
    nodes = {
        mid: SimpleNamespace(
            memory_id=mid, tenant_id="t", scope_key=target.scope_key, id=i, created_at=i, layer="source"
        )
        for i, mid in enumerate("abc")
    }
    reader = SimpleNamespace(
        get_record_any_status=lambda **kw: nodes[kw["memory_id"]],
        get_records_any_status_by_ids=lambda **kw: [nodes[mid] for mid in kw["memory_ids"]],
    )
    service = _queries(reader)
    edges = [MemoryRelationEdge(a, b, RelationType.SUPERSEDED_BY) for a, b in zip("abc", "bca")]
    for order in permutations(edges):
        reader.list_relations_for_memories = lambda memory_ids, order=order, **kw: [
            edge for edge in order if edge.from_memory_id in memory_ids or edge.to_memory_id in memory_ids
        ]
        assert [r.memory_id for r in service.get_record_versions(scope, memory_id="a")] == list("cba")
        result = service.get_record_lineage(scope, memory_id="a")
        assert len(result.edges) == 3
        assert [r.memory_id for r in result.superseded_from] == list("cb")
        assert [r.memory_id for r in result.superseded_by] == list("bc")
