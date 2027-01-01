"""装配引擎的读写、学习、投影与治理模块。"""

from __future__ import annotations

from dataclasses import dataclass

from aidev_memory.protocols import AlgorithmConfig as AlgorithmConfig

from aidev_memory_engine.algorithm import build_algorithm_config
from aidev_memory_engine.domain.models import ScoreWeights
from aidev_memory_engine.governance.behavior import BehaviorReviewer
from aidev_memory_engine.governance.catalog_dream import CatalogDreamRunner
from aidev_memory_engine.governance.derivation import MemoryDerivationService
from aidev_memory_engine.governance.maintenance import MemoryGovernanceService
from aidev_memory_engine.ingestion.extractor import SessionExtractor
from aidev_memory_engine.ingestion.redactor import GatewayRedactor
from aidev_memory_engine.ingestion.session import MemoryIngestService
from aidev_memory_engine.ports import (
    EmbeddingProviderPort,
    LLMInvokerFactoryPort,
    OwnerLockPort,
    TaskDispatcherPort,
    VectorStorePort,
)
from aidev_memory_engine.retrieval.projection import MemoryIndexProjector
from aidev_memory_engine.retrieval.query import MemoryQueryService
from aidev_memory_engine.storage import (
    GovernanceStore,
    ProjectionQueue,
    RecordReader,
    RecordWriter,
    SessionJournal,
    WriteReceipts,
)
from aidev_memory_engine.writing.writer import MemoryWriteService


@dataclass(frozen=True, slots=True)
class EngineRuntime:
    """由本地客户端或服务适配器持有的完整引擎实例。"""

    record_reader: RecordReader
    record_writer: RecordWriter
    governance_store: GovernanceStore
    outbox: ProjectionQueue
    vector_store: VectorStorePort
    session_buffer: SessionJournal
    owner_lock: OwnerLockPort
    task_dispatcher: TaskDispatcherPort
    embedding_provider: EmbeddingProviderPort
    llm_factory: LLMInvokerFactoryPort
    algorithm_config: AlgorithmConfig
    query_service: MemoryQueryService
    write_service: MemoryWriteService
    derivation_service: MemoryDerivationService
    ingest_service: MemoryIngestService
    behavior_reviewer: BehaviorReviewer
    catalog_dream_runner: CatalogDreamRunner
    governance_service: MemoryGovernanceService
    index_projector: MemoryIndexProjector


class ScopedEngine:
    """持有引擎运行时，为已完成身份校验的宿主提供按范围读写、学习和治理的统一入口。"""

    def __init__(self, runtime: EngineRuntime) -> None:
        self.runtime = runtime
        self.save = runtime.write_service.write_memory
        self.write_team_memory = runtime.write_service.write_team_memory
        self.update = runtime.write_service.update_record_content
        self.merge_memories = runtime.write_service.merge_memories
        self.delete = runtime.write_service.forget_record
        self.forget_team_memory = runtime.write_service.forget_team_memory
        self.record_citation = runtime.write_service.record_citation
        self.get_static_context = runtime.query_service.get_static_context
        self.browse_catalog = runtime.query_service.browse_catalog
        self.read_records = runtime.query_service.read_records
        self.search = runtime.query_service.search_memories
        self.list_records = runtime.query_service.list_records
        self.get = runtime.query_service.get_record_detail
        self.get_record_versions = runtime.query_service.get_record_versions
        self.list_record_events = runtime.query_service.list_record_events
        self.get_record_lineage = runtime.query_service.get_record_lineage
        self.ingest = runtime.ingest_service.receive_round
        self.receive_turn = runtime.ingest_service.receive_turn
        self.dispatch_idle_sessions = runtime.ingest_service.dispatch_idle_sessions
        self.flush_session = runtime.ingest_service.flush_session
        self.drain_scoped_target = runtime.governance_service.drain_scoped_target
        self.drain_scope = runtime.governance_service.drain_scope
        self.rebuild_catalog = runtime.governance_service.rebuild_catalog
        self.run_dream_derivation = runtime.governance_service.run_dream_derivation
        self.process_dirty_scopes = runtime.governance_service.process_dirty_scopes
        self.project_record = runtime.index_projector.project_record
        self.reconcile_pending_outbox = runtime.index_projector.reconcile_pending_outbox
        self.derive_memories = runtime.derivation_service.derive_memories


def build_runtime(
    *,
    reader: RecordReader,
    writer: RecordWriter,
    gov_store: GovernanceStore,
    outbox_repo: ProjectionQueue,
    session_buffer: SessionJournal,
    write_receipts: WriteReceipts,
    vector_store: VectorStorePort,
    lock: OwnerLockPort,
    dispatcher: TaskDispatcherPort,
    embedding: EmbeddingProviderPort,
    llm_factory: LLMInvokerFactoryPort,
    algorithm_config: AlgorithmConfig | None = None,
    weights: ScoreWeights = ScoreWeights(),
    sync_inline: bool = True,
    catalog_max_bytes: int = 8000,
    browse_max_bytes: int = 8000,
    read_max_bytes: int = 16000,
    min_governance_sources: int = 5,
    dream_ready_threshold: int = 30,
    batch_turn_threshold: int = 10,
    extract_max_chars: int = 14000,
    batch_idle_seconds: int = 600,
    memory_tool_names: tuple[str, ...] = (),
) -> EngineRuntime:
    algo_cfg = algorithm_config or build_algorithm_config(
        catalog_max_bytes=catalog_max_bytes,
        batch_turn_threshold=batch_turn_threshold,
        extract_max_chars=extract_max_chars,
        batch_idle_seconds=batch_idle_seconds,
    )
    redactor = GatewayRedactor()
    projector = MemoryIndexProjector(
        record_reader=reader,
        outbox=outbox_repo,
        vector_store=vector_store,
        embedding_provider=embedding,
        dispatcher=dispatcher,
        sync_index_inline=sync_inline,
    )
    behavior_reviewer = BehaviorReviewer(
        record_reader=reader,
        record_writer=writer,
        governance_store=gov_store,
        projector=projector,
        vector_store=vector_store,
        llm_factory=llm_factory,
        embedding_provider=embedding,
        dispatcher=dispatcher,
        algorithm_config=algo_cfg,
        dream_ready_threshold=dream_ready_threshold,
    )
    catalog_dream_runner = CatalogDreamRunner(
        record_reader=reader,
        record_writer=writer,
        governance_store=gov_store,
        projector=projector,
        vector_store=vector_store,
        owner_lock=lock,
        llm_factory=llm_factory,
        embedding_provider=embedding,
        behavior_reviewer=behavior_reviewer,
        algorithm_config=algo_cfg,
        catalog_max_bytes=catalog_max_bytes,
        min_governance_sources=min_governance_sources,
    )
    governance_service = MemoryGovernanceService(
        governance_store=gov_store,
        owner_lock=lock,
        behavior_reviewer=behavior_reviewer,
        catalog_dream_runner=catalog_dream_runner,
        dream_ready_threshold=dream_ready_threshold,
    )
    query_service = MemoryQueryService(
        record_reader=reader,
        record_writer=writer,
        governance_store=gov_store,
        vector_store=vector_store,
        embedding_provider=embedding,
        score_weights=weights,
        catalog_max_bytes=catalog_max_bytes,
        browse_max_bytes=browse_max_bytes,
        read_max_bytes=read_max_bytes,
    )
    write_service = MemoryWriteService(
        receipts=write_receipts,
        record_reader=reader,
        record_writer=writer,
        projector=projector,
        vector_store=vector_store,
        owner_lock=lock,
        llm_factory=llm_factory,
        redactor=redactor,
        embedding_provider=embedding,
        dispatcher=dispatcher,
        algorithm_config=algo_cfg,
    )
    derivation_service = MemoryDerivationService(
        record_reader=reader,
        record_writer=writer,
        projector=projector,
        owner_lock=lock,
        llm_factory=llm_factory,
        redactor=redactor,
        dispatcher=dispatcher,
        algorithm_config=algo_cfg,
    )
    ingest_service = MemoryIngestService(
        session_buffer=session_buffer,
        redactor=redactor,
        dispatcher=dispatcher,
        extract=SessionExtractor(llm_factory, redactor, algo_cfg, memory_tool_names),
        write=write_service.write_memory,
    )

    return EngineRuntime(
        record_reader=reader,
        record_writer=writer,
        governance_store=gov_store,
        outbox=outbox_repo,
        vector_store=vector_store,
        session_buffer=session_buffer,
        owner_lock=lock,
        task_dispatcher=dispatcher,
        embedding_provider=embedding,
        llm_factory=llm_factory,
        algorithm_config=algo_cfg,
        query_service=query_service,
        write_service=write_service,
        derivation_service=derivation_service,
        ingest_service=ingest_service,
        behavior_reviewer=behavior_reviewer,
        catalog_dream_runner=catalog_dream_runner,
        governance_service=governance_service,
        index_projector=projector,
    )
