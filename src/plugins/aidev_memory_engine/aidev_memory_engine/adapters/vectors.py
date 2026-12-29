"""本地向量和词项索引。"""

from __future__ import annotations

import json
import math
import re
import sqlite3
import threading
from collections import Counter
from contextlib import closing
from pathlib import Path
from typing import Any

from aidev_memory_engine.domain.enums import IndexKind
from aidev_memory_engine.domain.models import MAX_READ_SCOPES, VectorDocument, VectorSearchHit
from aidev_memory_engine.retrieval.fusion import fuse_results

_ASCII_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def check_scope_limit(scope_keys: list[str], *, max_scopes: int = MAX_READ_SCOPES) -> None:
    if len(scope_keys) > max_scopes:
        raise ValueError(f"单次向量检索作用域数量超上限：max={max_scopes}, got={len(scope_keys)}")


def _tokenize_terms(text: str) -> Counter[str]:
    """提取英文词元与中文单字加双字复合词元，供本地 SQLite 与内存双路检索复用。"""
    terms: Counter[str] = Counter()
    lower = (text or "").lower()
    for word in _ASCII_WORD_RE.findall(lower):
        terms[word] += 1
    for run in _CJK_RUN_RE.findall(lower):
        for ch in run:
            terms[ch] += 1
        for idx in range(len(run) - 1):
            terms[run[idx : idx + 2]] += 1
    return terms


def _cosine_similarity(vec_a: list[float], vec_b: list[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return max(0.0, dot / (norm_a * norm_b))


def _matches_scalar_filters(
    doc: VectorDocument,
    *,
    type_set: set[str] | None,
    layer_set: set[str] | None,
    id_set: set[str] | None,
) -> bool:
    if type_set is not None and doc.memory_type not in type_set:
        return False
    if layer_set is not None and doc.layer not in layer_set:
        return False
    return id_set is None or doc.memory_id in id_set


def _score_local_documents(
    candidates: list[VectorDocument],
    *,
    query: str,
    query_embedding: list[float] | None,
    channel: str,
    top_k: int,
) -> list[VectorSearchHit]:
    """在本地内存或 SQLite 候选集上执行 BM25 + Dense 加权 RRF 融合排序。"""
    if not candidates:
        return []

    use_lexical = channel in ("hybrid", "bm25")
    use_semantic = channel in ("hybrid", "dense")

    q_terms = _tokenize_terms(query) if use_lexical else Counter()
    has_semantic_input = bool(query_embedding)
    if not q_terms and (not use_semantic or not has_semantic_input):
        return [
            VectorSearchHit(memory_id=doc.memory_id, relevance_score=1.0, route_sources=())
            for doc in sorted(candidates, key=lambda item: item.memory_id)[:top_k]
        ]

    doc_terms_list = [_tokenize_terms(doc.summary) for doc in candidates]
    num_docs = len(candidates)
    avg_len = sum(sum(c.values()) for c in doc_terms_list) / max(num_docs, 1)

    df: Counter[str] = Counter()
    for d_terms in doc_terms_list:
        for term in d_terms:
            df[term] += 1

    k1 = 1.2
    b = 0.75
    lexical_scores: dict[str, float] = {}
    semantic_scores: dict[str, float] = {}

    max_possible_bm25 = 0.0
    for term in q_terms:
        idf = math.log(1.0 + (num_docs - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
        weight = 1.4 if len(term) >= 2 else 1.0
        max_possible_bm25 += idf * weight

    for doc, d_terms in zip(candidates, doc_terms_list):
        if use_lexical and q_terms:
            dl = max(sum(d_terms.values()), 1)
            raw_bm25 = 0.0
            for term in q_terms:
                tf = d_terms.get(term, 0)
                if tf <= 0:
                    continue
                idf = math.log(1.0 + (num_docs - df.get(term, 0) + 0.5) / (df.get(term, 0) + 0.5))
                weight = 1.4 if len(term) >= 2 else 1.0
                denom = tf + k1 * (1.0 - b + b * dl / max(avg_len, 1.0))
                raw_bm25 += idf * weight * (tf * (k1 + 1.0)) / denom
            if raw_bm25 > 0.0:
                lexical_scores[doc.memory_id] = min(1.0, raw_bm25 / max(max_possible_bm25, 1e-6))

        if use_semantic and query_embedding and doc.embedding:
            sim = _cosine_similarity(query_embedding, doc.embedding)
            if sim > 0.0:
                semantic_scores[doc.memory_id] = sim

    return fuse_results(dense_scores=semantic_scores, bm25_scores=lexical_scores, top_k=top_k)


class InMemoryVectorStore:
    """线程安全的纯内存混合检索引擎（按定长 scope_key 与 index_kind 分区）。"""

    def __init__(self, *, max_search_scopes: int = MAX_READ_SCOPES) -> None:
        self._lock = threading.RLock()
        self._max_search_scopes = max_search_scopes
        self._partitions: dict[tuple[str, str], dict[str, VectorDocument]] = {}

    def clear(self) -> None:
        with self._lock:
            self._partitions.clear()

    def ping(self) -> bool:
        return True

    def upsert(self, document: VectorDocument) -> None:
        with self._lock:
            bucket = self._partitions.setdefault((document.scope_key, document.index_kind), {})
            existing = bucket.get(document.memory_id)
            if existing is not None and existing.index_generation > document.index_generation:
                return
            bucket[document.memory_id] = document

    def delete(
        self,
        *,
        scope_key: str,
        memory_id: str,
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> None:
        del tenant_id
        with self._lock:
            bucket = self._partitions.get((scope_key, index_kind))
            if bucket is not None:
                bucket.pop(memory_id, None)

    def search(
        self,
        *,
        scope_keys: list[str],
        query: str,
        query_embedding: list[float] | None = None,
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        memory_ids: list[str] | None = None,
        index_kind: str = IndexKind.MEMORY.value,
        channel: str = "hybrid",
        top_k: int = 30,
        tenant_id: str = "default",
    ) -> list[VectorSearchHit]:
        del tenant_id
        if not scope_keys:
            return []
        check_scope_limit(scope_keys, max_scopes=self._max_search_scopes)
        with self._lock:
            docs: list[VectorDocument] = []
            for skey in scope_keys:
                docs.extend(self._partitions.get((skey, index_kind), {}).values())

        filtered = [
            doc
            for doc in docs
            if _matches_scalar_filters(
                doc,
                type_set=set(memory_types) if memory_types else None,
                layer_set=set(layers) if layers else None,
                id_set=set(memory_ids) if memory_ids is not None else None,
            )
        ]
        return _score_local_documents(
            filtered,
            query=query,
            query_embedding=query_embedding,
            channel=channel,
            top_k=top_k,
        )

    def get_vectors(
        self,
        *,
        scope_key: str,
        memory_ids: list[str],
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> dict[str, list[float]]:
        del tenant_id
        if not memory_ids:
            return {}
        with self._lock:
            bucket = self._partitions.get((scope_key, index_kind), {})
            return {mid: list(bucket[mid].embedding) for mid in memory_ids if mid in bucket and bucket[mid].embedding}


class SQLiteVectorStore:
    """基于本地 SQLite WAL 文件的多进程持久化混合检索引擎（纯三维 scope_key 主键）。"""

    def __init__(self, *, db_path: str, max_search_scopes: int = MAX_READ_SCOPES) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._max_search_scopes = max_search_scopes
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_vectors_v6 (
                    scope_key TEXT NOT NULL,
                    index_kind TEXT NOT NULL DEFAULT 'memory',
                    memory_id TEXT NOT NULL,
                    tenant_id TEXT NOT NULL,
                    namespace TEXT NOT NULL DEFAULT '',
                    user_id TEXT NOT NULL DEFAULT '',
                    memory_type TEXT NOT NULL,
                    layer TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    index_generation INTEGER NOT NULL,
                    embedding_json TEXT NOT NULL,
                    PRIMARY KEY (scope_key, index_kind, memory_id)
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_mv6_scope_kind_type
                ON memory_vectors_v6 (scope_key, index_kind, memory_type, layer)
                """
            )

    def upsert(self, document: VectorDocument) -> None:
        emb_json = json.dumps(document.embedding, ensure_ascii=False)
        with self._lock, closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT index_generation FROM memory_vectors_v6 "
                "WHERE scope_key = ? AND index_kind = ? AND memory_id = ?",
                (document.scope_key, document.index_kind, document.memory_id),
            ).fetchone()
            if row is not None and int(row[0]) > document.index_generation:
                return
            conn.execute(
                """
                INSERT INTO memory_vectors_v6 (
                    scope_key, index_kind, memory_id, tenant_id, namespace, user_id,
                    memory_type, layer, summary, index_generation, embedding_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(scope_key, index_kind, memory_id) DO UPDATE SET
                    namespace = excluded.namespace,
                    user_id = excluded.user_id,
                    memory_type = excluded.memory_type,
                    layer = excluded.layer,
                    summary = excluded.summary,
                    index_generation = excluded.index_generation,
                    embedding_json = excluded.embedding_json
                """,
                (
                    document.scope_key,
                    document.index_kind,
                    document.memory_id,
                    document.tenant_id,
                    document.namespace,
                    document.user_id,
                    document.memory_type,
                    document.layer,
                    document.summary,
                    document.index_generation,
                    emb_json,
                ),
            )

    def delete(
        self,
        *,
        scope_key: str,
        memory_id: str,
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> None:
        del tenant_id
        with self._lock, closing(self._connect()) as conn, conn:
            conn.execute(
                "DELETE FROM memory_vectors_v6 WHERE scope_key = ? AND index_kind = ? AND memory_id = ?",
                (scope_key, index_kind, memory_id),
            )

    def search(
        self,
        *,
        scope_keys: list[str],
        query: str,
        query_embedding: list[float] | None = None,
        memory_types: list[str] | None = None,
        layers: list[str] | None = None,
        memory_ids: list[str] | None = None,
        index_kind: str = IndexKind.MEMORY.value,
        channel: str = "hybrid",
        top_k: int = 30,
        tenant_id: str = "default",
    ) -> list[VectorSearchHit]:
        del tenant_id
        if not scope_keys:
            return []
        check_scope_limit(scope_keys, max_scopes=self._max_search_scopes)
        if memory_ids is not None and not memory_ids:
            return []
        placeholders = ", ".join("?" for _ in scope_keys)
        sql = (
            "SELECT scope_key, index_kind, memory_id, tenant_id, namespace, user_id, "
            "memory_type, layer, summary, index_generation, embedding_json "
            f"FROM memory_vectors_v6 WHERE scope_key IN ({placeholders}) AND index_kind = ?"
        )
        params: list[Any] = [*scope_keys, index_kind]
        for col, vals in (
            ("memory_type", memory_types),
            ("layer", layers),
            ("memory_id", memory_ids),
        ):
            if vals:
                ph = ", ".join("?" for _ in vals)
                sql += f" AND {col} IN ({ph})"
                params.extend(vals)

        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, params).fetchall()

        docs = [
            VectorDocument(
                scope_key=str(r[0]),
                index_kind=str(r[1]),
                memory_id=str(r[2]),
                tenant_id=str(r[3]),
                namespace=str(r[4]),
                user_id=str(r[5]),
                memory_type=str(r[6]),
                layer=str(r[7]),
                summary=str(r[8]),
                index_generation=int(r[9]),
                embedding=json.loads(r[10]) if r[10] else [],
            )
            for r in rows
        ]
        return _score_local_documents(
            docs,
            query=query,
            query_embedding=query_embedding,
            channel=channel,
            top_k=top_k,
        )

    def get_vectors(
        self,
        *,
        scope_key: str,
        memory_ids: list[str],
        index_kind: str = IndexKind.MEMORY.value,
        tenant_id: str = "default",
    ) -> dict[str, list[float]]:
        del tenant_id
        if not memory_ids:
            return {}
        id_ph = ", ".join("?" for _ in memory_ids)
        sql = (
            "SELECT memory_id, embedding_json FROM memory_vectors_v6 "
            f"WHERE scope_key = ? AND index_kind = ? AND memory_id IN ({id_ph})"
        )
        with self._lock, closing(self._connect()) as conn, conn:
            rows = conn.execute(sql, [scope_key, index_kind, *memory_ids]).fetchall()
        result: dict[str, list[float]] = {}
        for mid, emb_json in rows:
            vec = json.loads(emb_json) if emb_json else []
            if vec:
                result[str(mid)] = vec
        return result

    def ping(self) -> bool:
        try:
            with self._lock, closing(self._connect()) as conn, conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:  # noqa: BLE001 - 健康探针兜底返回不可用
            return False
