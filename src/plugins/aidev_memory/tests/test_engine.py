"""从独立客户端验证存储恢复、可见范围和学习。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from aidev_memory_engine import (
    ConflictError,
    MemoryEngine,
    MemoryNotFoundError,
    MemoryScope,
    ScopedTarget,
    ValidationError,
)
from aidev_memory_engine.adapters.testing import FakeLLMInvoker
from aidev_memory_engine.adapters.vectors import SQLiteVectorStore
from aidev_memory_engine.adapters.writer import SQLiteWriter
from aidev_memory_engine.domain.models import DeriveMemoryDraft


def _messages():
    return [
        {"role": "user", "message_id": "user-1", "content": "我每周用表格整理发货记录。"},
        {"role": "assistant", "message_id": "answer-1", "content": "好的。"},
    ]


@pytest.mark.parametrize("storage", [":memory:", "memory.db"])
def test_save_search_edit_and_forget(storage, tmp_path):
    path = storage if storage == ":memory:" else tmp_path / storage
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as engine:
        outcome = engine.save(user_id="alice", content="我使用 Python 处理周报。", idempotency_key="key")
        assert outcome.action == "ADD"
        mid = outcome.record.memory_id
        assert engine.search(user_id="alice", query="Python")[0].record.memory_id == mid
        assert not engine.search(user_id="bob", query="Python")
        with pytest.raises(MemoryNotFoundError):
            engine.get(user_id="bob", memory_id=mid)
        with pytest.raises(ValidationError):
            engine.save(user_id=" ", content="不能直接生成团队记忆")
        edited = engine.update(user_id="alice", memory_id=mid, content="我现在使用电子表格。")
        assert edited.memory_id != mid
        assert not engine.search(user_id="alice", query="Python")
        engine.delete(user_id="alice", memory_id=edited.memory_id)
        with pytest.raises(MemoryNotFoundError):
            engine.get(user_id="alice", memory_id=edited.memory_id)
        assert not engine.search(user_id="alice", query="电子表格")
        assert engine.save(user_id="alice", content="我使用 Python 处理周报。", idempotency_key="key").record is None


def test_namespace_and_receipts_survive_restart(tmp_path):
    path = tmp_path / "memory.db"
    kwargs = dict(user_id="alice", content="我用日历安排季度培训。", idempotency_key="k")
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as engine:
        saved = engine.save(**kwargs)
        assert "catalog" in engine.organize(user_id="alice")["steps"]
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as engine:
        assert engine.context(user_id="alice").catalog_version > 0
        assert engine.search(user_id="alice", query="季度培训")[0].record.memory_id == saved.record.memory_id
        assert engine.save(**kwargs).action == "SKIP"
        with pytest.raises(ConflictError):
            engine.save(user_id="alice", content="另一个请求", idempotency_key="k")
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path, namespace="other") as engine:
        assert engine.search(user_id="alice", query="季度培训") == []
        assert engine.save(**kwargs).action == "ADD"


def test_session_survives_restart_and_is_confirmed_once(tmp_path):
    path = tmp_path / "memory.db"
    kwargs = dict(user_id="alice", session_id="s")
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as engine:
        assert engine.ingest(**kwargs, messages=_messages(), flush=False) == []
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as engine:
        assert engine.flush(user_id="bob", session_id="s") == []
        assert len(engine.flush(**kwargs)) == 1
        assert engine.ingest(**kwargs, messages=_messages()) == []
        assert len(engine.search(user_id="alice", query="发货记录")) == 1
        with pytest.raises(ConflictError):
            engine.ingest(**kwargs, messages=[dict(_messages()[0], content="不同内容")])


def test_failure_after_extraction_replays_frozen_plan_without_partial_write(tmp_path):
    path = tmp_path / "memory.db"
    llm = FakeLLMInvoker()
    real_create = SQLiteWriter.create_record

    def interrupted(writer, **kwargs):
        real_create(writer, **kwargs)
        raise RuntimeError("模拟提交中断")

    with MemoryEngine(llm=llm, storage=path) as engine, patch.object(SQLiteWriter, "create_record", interrupted):
        with pytest.raises(RuntimeError, match="模拟提交中断"):
            engine.ingest(user_id="alice", session_id="s", messages=_messages())
        assert engine.reconcile()["scanned"] == 0
    calls = list(llm.calls)
    with MemoryEngine(llm=llm, storage=path) as engine:
        assert len(engine.flush(user_id="alice", session_id="s")) == 1
        assert engine.flush(user_id="alice", session_id="s") == []
        assert len(engine.search(user_id="alice", query="发货记录")) == 1
    assert calls and calls == llm.calls


def test_private_content_never_reaches_search_or_model():
    llm = FakeLLMInvoker()
    with MemoryEngine(llm=llm) as engine:
        assert engine.save(user_id="alice", content="<private>内部资料</private>").action == "SKIP"
        assert (
            engine.ingest(
                user_id="alice",
                session_id="s",
                messages=[
                    {"role": "user", "content": "<private>内部资料</private>"},
                ],
            )
            == []
        )
        assert not llm.calls
        assert not engine.search(user_id="alice", query="内部资料")


def test_conflict_in_later_message_rolls_back_entire_input():
    with MemoryEngine(llm=FakeLLMInvoker()) as engine:
        kwargs = dict(user_id="alice", session_id="chat")
        engine.ingest(**kwargs, messages=_messages())
        changed = [dict(_messages()[0], message_id="new"), dict(_messages()[1], content="已更改")]
        with pytest.raises(ConflictError):
            engine.ingest(**kwargs, messages=changed)
        assert engine.flush(**kwargs) == []
        assert engine.ingest(**kwargs, messages=[dict(changed[0], content="用户周末习惯去爬山。")])


def test_failed_projection_is_retried_after_restart(tmp_path):
    path = tmp_path / "memory.db"
    with (
        MemoryEngine(llm=FakeLLMInvoker(), storage=path) as client,
        patch.object(SQLiteVectorStore, "upsert", side_effect=TimeoutError),
    ):
        created = client.save(user_id="alice", content="我用日历安排季度培训。")
        assert client.reconcile()["scanned"] == 0
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as client:
        now = datetime.now(timezone.utc) + timedelta(minutes=1)
        with patch.object(client.scoped.runtime.index_projector, "_clock", return_value=now):
            assert client.reconcile() == {"scanned": 1, "synced": 1, "failed": 0}
        assert client.search(user_id="alice", query="季度培训")[0].record.memory_id == created.record.memory_id
        assert client.reconcile()["scanned"] == 0


def test_derived_conclusion_leaves_recall_after_all_sources_forgotten(tmp_path):
    target = ScopedTarget.of(tenant_id="default", namespace="default", user_id="alice")
    scope = MemoryScope(
        tenant_id="default", actor_id="alice", user_id="alice", read_scopes=(target,), write_targets={"default": target}
    )
    path = tmp_path / "memory.db"
    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as client:
        first = client.save(user_id="alice", content="我习惯用电子表格记录季度培训。")
        second = client.save(user_id="alice", content="我周末喜欢爬山。")
        sources = [first.record.memory_id, second.record.memory_id]
        created = client.scoped.derive_memories(
            scope,
            source_memory_ids=sources,
            edited_drafts=[
                DeriveMemoryDraft(
                    memory_type="experience", summary="建议提前安排培训和休息时间。", from_refs=tuple(sources)
                )
            ],
        ).created_records[0]
        links = client.scoped.get_record_lineage(scope, memory_id=created.memory_id)
        assert {item.memory_id for item in links.upstream_sources} == set(sources)
        client.organize(user_id="alice")
        for mid in sources:
            client.delete(user_id="alice", memory_id=mid)

    with MemoryEngine(llm=FakeLLMInvoker(), storage=path) as client:
        assert "review" in client.organize(user_id="alice")["steps"]
        assert not client.search(user_id="alice", query="培训")
        assert len(client.scoped.list_records(scope, include_inactive=True)) == 3
