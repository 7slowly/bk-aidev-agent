# -*- coding: utf-8 -*-
"""后台治理状态机编排服务：按四级优先级（① behavior → ② review → ③ catalog → ④ dream）驱动单作用域排空。"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from aidev_memory_engine.domain.models import (
    BehaviorRecord,
    CatalogSnapshot,
    MemoryItem,
    MemoryScope,
    ScopeMaintenanceState,
)
from aidev_memory_engine.domain.visibility import resolve_governance_target
from aidev_memory_engine.governance.behavior import BehaviorReviewer
from aidev_memory_engine.governance.catalog_dream import CatalogDreamRunner
from aidev_memory_engine.ports import OwnerLockPort
from aidev_memory_engine.storage import GovernanceStore

logger = logging.getLogger(__name__)


class MemoryGovernanceService:
    """单作用域四级优先级状态机编排器：组合 BehaviorReviewer 与 CatalogDreamRunner。"""

    def __init__(
        self,
        *,
        governance_store: GovernanceStore,
        owner_lock: OwnerLockPort,
        behavior_reviewer: BehaviorReviewer,
        catalog_dream_runner: CatalogDreamRunner,
        dream_ready_threshold: int = 30,
    ) -> None:
        self._governance_store = governance_store
        self._owner_lock = owner_lock
        self._behavior_reviewer = behavior_reviewer
        self._catalog_dream_runner = catalog_dream_runner
        self._dream_ready_threshold = max(2, int(dream_ready_threshold))

    def drain_scoped_target(
        self,
        scope: MemoryScope,
        *,
        namespace: str = "",
        team: bool = False,
        max_steps: int = 8,
    ) -> dict[str, Any]:
        """校验调用作用域后排空授权单作用域状态机。"""
        target = resolve_governance_target(scope, namespace=namespace, team=team)
        res = self.drain_scope(
            tenant_id=target.tenant_id,
            scope_key=target.scope_key,
            actor_id=scope.actor_id,
            max_steps=max_steps,
        )
        return {
            "namespace": target.namespace,
            "user_id": target.user_id,
            "scope_key": target.scope_key,
            "steps": list(res["steps"]),
        }

    def drain_scope(
        self,
        *,
        tenant_id: str,
        scope_key: str,
        max_steps: int = 50,
        actor_id: str = "system:dream",
    ) -> dict[str, Any]:
        """按严格优先级单步排空单作用域后台待办：锁外计算、短锁提交防并发覆盖，异常移尾退避。"""
        del tenant_id
        executed: list[str] = []
        failed_behaviors: set[str] = set()
        failed_reviews: set[str] = set()
        catalog_failed = False
        dream_failed = False
        state = self._governance_store.get_scope_state(scope_key=scope_key)
        if state is None:
            return {"scope_key": scope_key, "steps": executed}

        for _ in range(max(1, max_steps)):
            state = self._governance_store.get_scope_state(scope_key=scope_key)
            if state is None:
                break

            next_beh = next((mid for mid in state.behavior_pending_ids if mid not in failed_behaviors), None)
            if next_beh is not None:
                if self._drain_one_behavior(state, target_id=next_beh, actor_id=actor_id):
                    executed.append("behavior")
                else:
                    failed_behaviors.add(next_beh)
                continue

            next_rev = next((mid for mid in state.review_pending_ids if mid not in failed_reviews), None)
            if next_rev is not None:
                if self._drain_one_review(state, derived_id=next_rev, actor_id=actor_id):
                    executed.append("review")
                else:
                    failed_reviews.add(next_rev)
                continue

            if state.catalog_dirty and not catalog_failed:
                if self._drain_catalog_step(state, actor_id=actor_id):
                    executed.append("catalog")
                else:
                    catalog_failed = True
                continue

            if len(state.ready_source_ids) >= self._dream_ready_threshold and not dream_failed:
                if self._drain_dream_step(state, actor_id=actor_id):
                    executed.append("dream")
                else:
                    dream_failed = True
                continue
            break

        return {"scope_key": scope_key, "steps": executed}

    def _drain_one_behavior(self, state: ScopeMaintenanceState, *, target_id: str, actor_id: str) -> bool:
        try:
            saved = self.extract_behavior_for_record(tenant_id=state.tenant_id, memory_id=target_id, actor_id=actor_id)
        except Exception as exc:  # noqa: BLE001 - 单条毒丸移至队尾并留痕，不阻塞其余待办
            logger.warning(
                "单作用域行为提取异常，退避移尾 scope=%s memory_id=%s err=%s", state.scope_key, target_id, exc
            )
            with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
                latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
                if target_id not in latest.behavior_pending_ids:
                    return False
                rotated = tuple(mid for mid in latest.behavior_pending_ids if mid != target_id) + (target_id,)
                self._governance_store.save_scope_state(
                    replace(latest, behavior_pending_ids=rotated, last_error=f"behavior:{target_id}:{exc}"),
                    dream_ready_threshold=self._dream_ready_threshold,
                )
            return False

        with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
            latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
            if target_id not in latest.behavior_pending_ids:
                return True
            next_beh = tuple(mid for mid in latest.behavior_pending_ids if mid != target_id)
            next_ready = list(latest.ready_source_ids)
            if saved is not None and target_id not in next_ready:
                next_ready.append(target_id)
            self._governance_store.save_scope_state(
                replace(latest, behavior_pending_ids=next_beh, ready_source_ids=tuple(next_ready), last_error=""),
                dream_ready_threshold=self._dream_ready_threshold,
            )
        return True

    def _drain_one_review(self, state: ScopeMaintenanceState, *, derived_id: str, actor_id: str) -> bool:
        started_review_rev = state.review_revision_for(derived_id)
        try:
            outcome = self.review_single_derived(
                tenant_id=state.tenant_id,
                derived_memory_id=derived_id,
                actor_id=actor_id,
            )
        except Exception as exc:  # noqa: BLE001 - 单条复核异常移尾退避，保障状态机活性
            logger.warning("单作用域复核异常，退避移尾 scope=%s memory_id=%s err=%s", state.scope_key, derived_id, exc)
            with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
                latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
                if derived_id not in latest.review_pending_ids:
                    return False
                rotated = tuple(mid for mid in latest.review_pending_ids if mid != derived_id) + (derived_id,)
                self._governance_store.save_scope_state(
                    replace(latest, review_pending_ids=rotated, last_error=f"review:{derived_id}:{exc}"),
                    dream_ready_threshold=self._dream_ready_threshold,
                )
            return False

        with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
            latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
            if derived_id not in latest.review_pending_ids:
                return True
            if latest.review_revision_for(derived_id) != started_review_rev:
                return True
            next_rev = tuple(mid for mid in latest.review_pending_ids if mid != derived_id)
            dirty = bool(latest.catalog_dirty or outcome.get("decision") in ("UPDATE", "INVALIDATE"))
            self._governance_store.save_scope_state(
                replace(latest, review_pending_ids=next_rev, catalog_dirty=dirty, last_error=""),
                dream_ready_threshold=self._dream_ready_threshold,
            )
        return True

    def _drain_catalog_step(self, state: ScopeMaintenanceState, *, actor_id: str) -> bool:
        try:
            _, own_revision_bumps = self._catalog_dream_runner.rebuild_scope_catalog_with_bumps(
                tenant_id=state.tenant_id,
                namespace=state.namespace,
                user_id=state.user_id,
                scope_key=state.scope_key,
                actor_id=actor_id,
                force_llm=False,
            )
        except Exception as exc:  # noqa: BLE001 - 目录整理失败记录错误摘要并退避
            logger.warning("单作用域目录重建异常，记录错误并退避 scope=%s err=%s", state.scope_key, exc)
            with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
                latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
                self._governance_store.save_scope_state(
                    replace(latest, last_error=f"catalog:{exc}"),
                    dream_ready_threshold=self._dream_ready_threshold,
                )
            return False

        with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
            latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
            concurrent_write = latest.work_revision != (state.work_revision + own_revision_bumps)
            self._governance_store.save_scope_state(
                replace(latest, catalog_dirty=bool(concurrent_write), last_error=""),
                dream_ready_threshold=self._dream_ready_threshold,
            )
        return True

    def _drain_dream_step(self, state: ScopeMaintenanceState, *, actor_id: str) -> bool:
        consumed = set(state.ready_source_ids)
        try:
            created = self.run_scope_dream(
                tenant_id=state.tenant_id,
                namespace=state.namespace,
                user_id=state.user_id,
                scope_key=state.scope_key,
                actor_id=actor_id,
                seed_source_ids=list(state.ready_source_ids),
                force=True,
                # 状态机本步会将 catalog_dirty 置位，交由 P3 统一刷新目录，避免同次 Dream 重复重建两次目录
                rebuild_catalog=False,
            )
        except Exception as exc:  # noqa: BLE001 - Dream 归纳异常记录错误摘要并退避
            logger.warning("单作用域 Dream 派生异常，记录错误并退避 scope=%s err=%s", state.scope_key, exc)
            with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
                latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
                self._governance_store.save_scope_state(
                    replace(latest, last_error=f"dream:{exc}"),
                    dream_ready_threshold=self._dream_ready_threshold,
                )
            return False

        with self._owner_lock.acquire_owner_lock(owner_key=state.scope_key):
            latest = self._governance_store.get_scope_state(scope_key=state.scope_key) or state
            remaining_ready = tuple(mid for mid in latest.ready_source_ids if mid not in consumed)
            self._governance_store.save_scope_state(
                replace(
                    latest,
                    ready_source_ids=remaining_ready,
                    catalog_dirty=bool(latest.catalog_dirty or created),
                    last_error="",
                ),
                dream_ready_threshold=self._dream_ready_threshold,
            )
        return True

    def extract_behavior_for_record(
        self, *, tenant_id: str, memory_id: str, actor_id: str = "system:dream"
    ) -> BehaviorRecord | None:
        return self._behavior_reviewer.extract_behavior_for_record(
            tenant_id=tenant_id, memory_id=memory_id, actor_id=actor_id
        )

    def review_derived_after_source_change(
        self,
        *,
        tenant_id: str,
        source_memory_id: str,
        change_kind: str,
        actor_id: str = "system:dream",
    ) -> list[dict[str, Any]]:
        return self._behavior_reviewer.review_derived_after_source_change(
            tenant_id=tenant_id,
            source_memory_id=source_memory_id,
            change_kind=change_kind,
            actor_id=actor_id,
        )

    def review_single_derived(
        self,
        *,
        tenant_id: str,
        derived_memory_id: str,
        actor_id: str = "system:dream",
        trigger_source_id: str = "",
        change_kind: str = "updated",
    ) -> dict[str, Any]:
        return self._behavior_reviewer.review_single_derived(
            tenant_id=tenant_id,
            derived_memory_id=derived_memory_id,
            actor_id=actor_id,
            trigger_source_id=trigger_source_id,
            change_kind=change_kind,
        )

    def rebuild_catalog(
        self,
        scope: MemoryScope,
        *,
        namespace: str = "",
        team: bool = False,
        force_llm: bool = False,
    ) -> CatalogSnapshot:
        """按当前作用域解析目标单作用域并执行目录整理。"""
        target = resolve_governance_target(scope, namespace=namespace, team=team)
        return self.rebuild_scope_catalog(
            tenant_id=target.tenant_id,
            namespace=target.namespace,
            user_id=target.user_id,
            scope_key=target.scope_key,
            actor_id=scope.actor_id,
            force_llm=force_llm,
        )

    def rebuild_scope_catalog(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str = "",
        actor_id: str = "system:dream",
        force_llm: bool = False,
    ) -> CatalogSnapshot:
        return self._catalog_dream_runner.rebuild_scope_catalog(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=scope_key,
            actor_id=actor_id,
            force_llm=force_llm,
        )

    def run_dream_derivation(
        self,
        scope: MemoryScope,
        *,
        namespace: str = "",
        team: bool = False,
        force: bool = False,
    ) -> list[MemoryItem]:
        """按当前作用域解析目标单作用域并执行 Dream 派生归纳。"""
        target = resolve_governance_target(scope, namespace=namespace, team=team)
        return self.run_scope_dream(
            tenant_id=target.tenant_id,
            namespace=target.namespace,
            user_id=target.user_id,
            scope_key=target.scope_key,
            actor_id=scope.actor_id,
            source_type=scope.source_type,
            source_id=scope.source_id or "dream_worker",
            force=force,
        )

    def run_scope_dream(
        self,
        *,
        tenant_id: str,
        namespace: str,
        user_id: str,
        scope_key: str = "",
        actor_id: str = "system:dream",
        source_type: str = "agent",
        source_id: str = "dream_worker",
        seed_source_ids: list[str] | None = None,
        force: bool = False,
        rebuild_catalog: bool = True,
    ) -> list[MemoryItem]:
        return self._catalog_dream_runner.run_scope_dream(
            tenant_id=tenant_id,
            namespace=namespace,
            user_id=user_id,
            scope_key=scope_key,
            actor_id=actor_id,
            source_type=source_type,
            source_id=source_id,
            seed_source_ids=seed_source_ids,
            force=force,
            rebuild_catalog=rebuild_catalog,
        )

    def process_dirty_scopes(self, *, limit: int = 50) -> dict[str, int]:
        """事件驱动消费待维护作用域：严格按唯一事实源 MemoryScopeState 排空四级优先级状态机。"""
        pending_states = self._governance_store.list_pending_scope_states(limit=limit)
        drained = 0
        for st in pending_states:
            try:
                res = self.drain_scope(
                    tenant_id=st.tenant_id,
                    scope_key=st.scope_key,
                    actor_id="system:dirty_worker",
                )
            except Exception:
                logger.exception("单作用域治理失败，保留待办 scope=%s", st.scope_key)
                continue
            if res["steps"]:
                drained += 1
        return {"popped": len(pending_states), "rebuilt": drained}
