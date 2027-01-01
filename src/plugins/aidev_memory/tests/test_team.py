"""个人对话只能读取已授权的团队资料，写入需要明确的团队目标。"""

from dataclasses import replace

import pytest
from aidev_memory_engine import (
    MemoryEngine,
    MemoryNotFoundError,
    MemoryScope,
    PermissionDeniedError,
    RecordReadOnlyError,
    ScopedTarget,
    ValidationError,
    WriteMemoryCommand,
)
from aidev_memory_engine.adapters.testing import FakeLLMInvoker


def target(namespace, user=""):
    return ScopedTarget.of(tenant_id="example", namespace=namespace, user_id=user)


def test_teams_are_explicit_and_replacements_keep_the_original_target(tmp_path):
    team, other = target("team"), target("other")
    personal = target("team", "alice")
    reader = MemoryScope(
        tenant_id="example",
        user_id="alice",
        actor_id="alice",
        read_scopes=(personal, team),
        write_targets={"default": personal},
    )
    editor = replace(reader, team_write_targets=(team, other))
    command = WriteMemoryCommand("fact", "发版需要准备回滚清单。")

    with MemoryEngine(llm=FakeLLMInvoker(), storage=tmp_path / "team.db") as client:
        engine = client.scoped
        with pytest.raises(PermissionDeniedError):
            engine.write_team_memory(reader, command)
        with pytest.raises(PermissionDeniedError):
            engine.write_team_memory(editor, replace(command, is_auto_extract=True), target_namespace="team")
        with pytest.raises(ValidationError, match="指定目标"):
            engine.write_team_memory(editor, command)
        created = engine.write_team_memory(editor, command, target_namespace="team").record
        assert created.is_team
        assert engine.search(reader, query="回滚清单")[0].record.memory_id == created.memory_id
        with pytest.raises(RecordReadOnlyError):
            engine.delete(reader, memory_id=created.memory_id)
        replacement = WriteMemoryCommand(
            "fact", "发版前要演练回滚。", replace_memory_id=created.memory_id, idempotency_key="update"
        )
        with pytest.raises(PermissionDeniedError):
            engine.write_team_memory(editor, replacement, target_namespace="other")
        with pytest.raises(RecordReadOnlyError):
            engine.save(editor, replacement)
        updated = engine.write_team_memory(editor, replacement, target_namespace="team")
        replayed = engine.write_team_memory(editor, replacement, target_namespace="team")
        assert replayed.action == "SKIP" and replayed.record.memory_id == updated.record.memory_id
        with pytest.raises(MemoryNotFoundError):
            engine.write_team_memory(editor, replace(replacement, idempotency_key="new"), target_namespace="team")
        engine.forget_team_memory(editor, memory_id=updated.record.memory_id)
        assert not engine.search(reader, query="演练回滚")


def test_scopes_cannot_mix_personal_owners_or_change_targets_after_validation():
    personal = target("shared", "alice")
    with pytest.raises(ValueError, match="当前用户"):
        MemoryScope(tenant_id="example", user_id="bob", actor_id="bob", read_scopes=(personal,))
    with pytest.raises(ValueError, match="当前用户"):
        MemoryScope(tenant_id="example", user_id="bob", actor_id="bob", write_targets={"default": personal})
    valid = MemoryScope(tenant_id="example", user_id="alice", actor_id="alice", write_targets={"default": personal})
    with pytest.raises(TypeError):
        valid.write_targets["default"] = target("team")


def test_read_access_does_not_select_a_write_target():
    team = target("team")
    reader = MemoryScope(tenant_id="example", actor_id="alice", user_id="alice", read_scopes=(team,))
    editor = replace(reader, team_write_targets=(team,))
    readonly = replace(editor, scopes=("memory:read",))
    with MemoryEngine(llm=FakeLLMInvoker()) as client:
        for scope in (reader, editor):
            with pytest.raises(PermissionDeniedError):
                client.scoped.drain_scoped_target(scope)
            with pytest.raises(PermissionDeniedError):
                client.scoped.flush_session(scope, session_id="one")
            with pytest.raises(PermissionDeniedError):
                scope.resolve_derivation_target([], ())
        with pytest.raises(PermissionDeniedError):
            client.scoped.rebuild_catalog(readonly, team=True)
        with pytest.raises(PermissionDeniedError):
            client.scoped.run_dream_derivation(readonly, team=True)
        assert client.scoped.rebuild_catalog(editor, team=True).scope_key == team.scope_key


def test_shared_target_isolates_conversations_and_append_permissions():
    shared = target("shared", "alice")
    team = target("shared")
    scope = MemoryScope(
        tenant_id="example",
        actor_id="alice",
        user_id="alice",
        caller_app_id="a",
        read_scopes=(shared, team),
        write_targets={"default": shared},
        team_write_targets=(team,),
        team_append_only=True,
    )
    other = replace(scope, caller_app_id="b")
    assert scope.session_scope_key != other.session_scope_key
    assert scope.read_scope_keys == other.read_scope_keys
    assert not scope.writable_team_scope_keys
    command = WriteMemoryCommand(summary="团队约定周三评审", memory_type="fact")
    with MemoryEngine(llm=FakeLLMInvoker()) as client:
        with pytest.raises(PermissionDeniedError):
            client.scoped.write_team_memory(scope, command)
        saved = client.scoped.write_team_memory(scope, command, target_namespace="shared").record
        assert saved.is_team
        with pytest.raises(PermissionDeniedError):
            client.scoped.write_team_memory(
                scope, replace(command, replace_memory_id=saved.memory_id), target_namespace="shared"
            )
        with pytest.raises(PermissionDeniedError):
            scope.resolve_derivation_target([saved], ())
