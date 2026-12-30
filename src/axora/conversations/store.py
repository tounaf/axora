"""AX-13 — Conversation persistence.

Port `ConversationStore` with two implementations:

- `SqlConversationStore` — durable store bound to ONE tenant's
  session_factory. Tables `axora_conversations` / `axora_messages`
  live in the tenant business database: isolation by construction,
  RGPD = drop tenant DB.
- `InMemoryConversationStore` — same interface over dicts, used by
  legacy mono-tenant mode and evals.

Both implement a bounded context window (`context_for_agent`) so the
LLM prompt cost stays constant however long the conversation grows,
and keep a rolling `summary` watermark for the async compactor.
"""

from __future__ import annotations

import base64
import datetime
import json
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from sqlalchemy import (
    JSON,
    BigInteger,
    Column,
    DateTime,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    delete,
    func,
    select,
    text,
    update,
)

from axora.config import settings

logger = logging.getLogger("axora.conversations.store")

# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


def _utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt: datetime.datetime | None) -> str:
    if dt is None:
        return _utcnow().isoformat()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.isoformat()


@dataclass
class ConversationMeta:
    id: str
    title: str | None = None
    status: str = "active"
    summary: str | None = None
    summary_seq: int = 0
    summarized_count: int = 0
    message_count: int = 0
    context_entity: str | None = None
    known_entities: list[str] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""


@dataclass
class MessageRecord:
    id: str
    seq: int
    role: str
    content: str
    view_type: str | None = None
    view_data: Any | None = None
    tokens_estimate: int = 0
    created_at: str = ""


@dataclass
class AgentContextWindow:
    """What the agent actually sees: rolling summary + bounded verbatim window."""

    summary: str | None
    messages: list[dict[str, str]]  # [{role, content}]
    window_start_seq: int = 0       # oldest seq included verbatim (for compaction)


def _estimate_tokens(content: str) -> int:
    return max(1, (len(content) + 3) // 4)


def _auto_title(content: str, max_len: int = 80) -> str:
    title = " ".join(content.split())
    return title[:max_len] + ("…" if len(title) > max_len else "")


def _encode_cursor(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode()


def _decode_cursor(cursor: str | None) -> str | None:
    if not cursor:
        return None
    try:
        return base64.urlsafe_b64decode(cursor.encode()).decode()
    except Exception:
        return None


def _build_agent_window(
    records: list[MessageRecord],
    summary: str | None,
    max_messages: int,
    token_budget: int,
) -> AgentContextWindow:
    """Slice the verbatim window: last `max_messages` AND <= token_budget.

    `records` must be chronological (seq asc). Always keeps >= 2 messages
    so the current turn is never empty.
    """
    window: list[MessageRecord] = []
    tokens = 0
    for rec in reversed(records):
        if len(window) >= max_messages:
            break
        cost = rec.tokens_estimate or _estimate_tokens(rec.content)
        if window and tokens + cost > token_budget:
            break
        window.append(rec)
        tokens += cost
    if len(window) < 2 and records:
        window = records[-2:]
    window.reverse()
    start_seq = window[0].seq if window else 0
    return AgentContextWindow(
        summary=summary,
        messages=[{"role": m.role, "content": m.content} for m in window],
        window_start_seq=start_seq,
    )


# ---------------------------------------------------------------------------
# SQL schema (tenant DB, technical tables — outside the business manifest)
# ---------------------------------------------------------------------------

axora_meta = MetaData()

axora_conversations = Table(
    "axora_conversations",
    axora_meta,
    Column("id", String(36), primary_key=True),
    Column("title", String(160), nullable=True),
    Column("status", String(16), nullable=False, default="active"),
    Column("summary", Text, nullable=True),
    Column("summary_seq", BigInteger, nullable=False, default=0),
    Column("summarized_count", Integer, nullable=False, default=0),
    Column("message_count", Integer, nullable=False, default=0),
    Column("context_entity", String(200), nullable=True),
    Column("known_entities", JSON, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False),
)

axora_messages = Table(
    "axora_messages",
    axora_meta,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", String(36), nullable=False),
    Column("seq", BigInteger, nullable=False),
    Column("role", String(16), nullable=False),
    Column("content", Text, nullable=False),
    Column("view_type", String(32), nullable=True),
    Column("view_data", JSON, nullable=True),
    Column("tokens_estimate", Integer, nullable=False, default=0),
    Column("created_at", DateTime(timezone=True), nullable=False),
)


async def ensure_axora_tables(engine) -> None:
    """Idempotent technical migration — safe under multi-worker."""
    async with engine.begin() as conn:
        await conn.run_sync(axora_meta.create_all)


# ---------------------------------------------------------------------------
# Port
# ---------------------------------------------------------------------------


class ConversationStore(Protocol):
    async def get_or_create(
        self, conversation_id: str | None, first_user_message: str | None = None
    ) -> ConversationMeta: ...

    async def get_conversation(self, conversation_id: str) -> ConversationMeta | None: ...

    async def append(
        self,
        conversation_id: str,
        role: str,
        content: str,
        view_type: str | None = None,
        view_data: Any | None = None,
    ) -> MessageRecord: ...

    async def list_conversations(
        self, cursor: str | None = None, limit: int = 50
    ) -> tuple[list[ConversationMeta], str | None]: ...

    async def list_messages(
        self, conversation_id: str, cursor: str | None = None, limit: int = 100
    ) -> tuple[list[MessageRecord], str | None]: ...

    async def context_for_agent(self, conversation_id: str) -> AgentContextWindow: ...

    async def update_state(
        self,
        conversation_id: str,
        context_entity: str | None,
        known_entities: list[str],
    ) -> None: ...

    async def rename(self, conversation_id: str, title: str) -> None: ...

    async def delete(self, conversation_id: str) -> None: ...

    async def unsummarized_beyond_window(self, conversation_id: str) -> int: ...

    async def messages_for_summary(
        self, conversation_id: str, after_seq: int, limit: int
    ) -> list[MessageRecord]: ...

    async def set_summary(
        self, conversation_id: str, summary: str, through_seq: int, count: int
    ) -> None: ...


# ---------------------------------------------------------------------------
# SQL implementation
# ---------------------------------------------------------------------------


def _row_to_meta(row) -> ConversationMeta:
    return ConversationMeta(
        id=row.id,
        title=row.title,
        status=row.status,
        summary=row.summary,
        summary_seq=int(row.summary_seq or 0),
        summarized_count=int(row.summarized_count or 0),
        message_count=int(row.message_count or 0),
        context_entity=row.context_entity,
        known_entities=list(row.known_entities or []),
        created_at=_iso(row.created_at),
        updated_at=_iso(row.updated_at),
    )


def _row_to_message(row) -> MessageRecord:
    return MessageRecord(
        id=row.id,
        seq=int(row.seq),
        role=row.role,
        content=row.content,
        view_type=row.view_type,
        view_data=row.view_data,
        tokens_estimate=int(row.tokens_estimate or 0),
        created_at=_iso(row.created_at),
    )


class SqlConversationStore:
    """Durable store bound to one tenant database."""

    def __init__(self, session_factory) -> None:
        self._sf = session_factory

    async def get_or_create(
        self, conversation_id: str | None, first_user_message: str | None = None
    ) -> ConversationMeta:
        if conversation_id:
            meta = await self.get_conversation(conversation_id)
            if meta is not None:
                return meta
        cid = conversation_id or str(uuid.uuid4())
        now = _utcnow()
        async with self._sf() as session:
            await session.execute(
                axora_conversations.insert().values(
                    id=cid,
                    title=_auto_title(first_user_message) if first_user_message else None,
                    status="active",
                    summary=None,
                    summary_seq=0,
                    summarized_count=0,
                    message_count=0,
                    context_entity=None,
                    known_entities=[],
                    created_at=now,
                    updated_at=now,
                )
            )
            await session.commit()
        meta = await self.get_conversation(cid)
        assert meta is not None
        return meta

    async def get_conversation(self, conversation_id: str) -> ConversationMeta | None:
        async with self._sf() as session:
            row = (
                await session.execute(
                    select(axora_conversations).where(
                        axora_conversations.c.id == conversation_id
                    )
                )
            ).first()
        return _row_to_meta(row) if row else None

    async def append(
        self,
        conversation_id: str,
        role: str,
        content: str,
        view_type: str | None = None,
        view_data: Any | None = None,
    ) -> MessageRecord:
        now = _utcnow()
        mid = str(uuid.uuid4())
        tokens = _estimate_tokens(content)
        async with self._sf() as session:
            async with session.begin():
                max_seq = (
                    await session.execute(
                        select(func.max(axora_messages.c.seq)).where(
                            axora_messages.c.conversation_id == conversation_id
                        )
                    )
                ).scalar() or 0
                seq = int(max_seq) + 1
                await session.execute(
                    axora_messages.insert().values(
                        id=mid,
                        conversation_id=conversation_id,
                        seq=seq,
                        role=role,
                        content=content,
                        view_type=view_type,
                        view_data=view_data,
                        tokens_estimate=tokens,
                        created_at=now,
                    )
                )
                conv = (
                    await session.execute(
                        select(axora_conversations).where(
                            axora_conversations.c.id == conversation_id
                        )
                    )
                ).first()
                updates: dict[str, Any] = {
                    "message_count": (conv.message_count or 0) + 1,
                    "updated_at": now,
                }
                if conv.title is None and role == "user":
                    updates["title"] = _auto_title(content)
                await session.execute(
                    update(axora_conversations)
                    .where(axora_conversations.c.id == conversation_id)
                    .values(**updates)
                )
        return MessageRecord(
            id=mid, seq=seq, role=role, content=content,
            view_type=view_type, view_data=view_data,
            tokens_estimate=tokens, created_at=_iso(now),
        )

    async def list_conversations(
        self, cursor: str | None = None, limit: int = 50
    ) -> tuple[list[ConversationMeta], str | None]:
        limit = max(1, min(limit, 100))
        stmt = select(axora_conversations).where(
            axora_conversations.c.status == "active"
        )
        cur = _decode_cursor(cursor)
        if cur:
            try:
                cur_updated, cur_id = cur.split("|", 1)
                cur_dt = datetime.datetime.fromisoformat(cur_updated)
                stmt = stmt.where(
                    (axora_conversations.c.updated_at < cur_dt)
                    | (
                        (axora_conversations.c.updated_at == cur_dt)
                        & (axora_conversations.c.id < cur_id)
                    )
                )
            except (ValueError, AttributeError):
                pass
        stmt = stmt.order_by(
            axora_conversations.c.updated_at.desc(), axora_conversations.c.id.desc()
        ).limit(limit + 1)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).all()
        items = [_row_to_meta(r) for r in rows[:limit]]
        next_cursor = None
        if len(rows) > limit and items:
            last = items[-1]
            next_cursor = _encode_cursor(f"{last.updated_at}|{last.id}")
        return items, next_cursor

    async def list_messages(
        self, conversation_id: str, cursor: str | None = None, limit: int = 100
    ) -> tuple[list[MessageRecord], str | None]:
        limit = max(1, min(limit, 500))
        stmt = select(axora_messages).where(
            axora_messages.c.conversation_id == conversation_id
        )
        cur_seq = _decode_cursor(cursor)
        if cur_seq:
            try:
                stmt = stmt.where(axora_messages.c.seq > int(cur_seq))
            except ValueError:
                pass
        stmt = stmt.order_by(axora_messages.c.seq.asc()).limit(limit + 1)
        async with self._sf() as session:
            rows = (await session.execute(stmt)).all()
        msgs = [_row_to_message(r) for r in rows[:limit]]
        next_cursor = _encode_cursor(str(msgs[-1].seq)) if len(rows) > limit and msgs else None
        return msgs, next_cursor

    async def context_for_agent(self, conversation_id: str) -> AgentContextWindow:
        # Fetch a bounded tail — enough for window + token budget + margin.
        fetch_n = max(settings.AGENT_HISTORY_WINDOW * 4, 80)
        stmt = (
            select(axora_messages)
            .where(axora_messages.c.conversation_id == conversation_id)
            .order_by(axora_messages.c.seq.desc())
            .limit(fetch_n)
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).all()
            conv_row = (
                await session.execute(
                    select(axora_conversations.c.summary).where(
                        axora_conversations.c.id == conversation_id
                    )
                )
            ).first()
        records = [_row_to_message(r) for r in reversed(rows)]
        return _build_agent_window(
            records,
            conv_row.summary if conv_row else None,
            max_messages=settings.AGENT_HISTORY_WINDOW,
            token_budget=settings.AGENT_HISTORY_TOKEN_BUDGET,
        )

    async def update_state(
        self,
        conversation_id: str,
        context_entity: str | None,
        known_entities: list[str],
    ) -> None:
        async with self._sf() as session:
            await session.execute(
                update(axora_conversations)
                .where(axora_conversations.c.id == conversation_id)
                .values(
                    context_entity=context_entity,
                    known_entities=list(known_entities or []),
                    updated_at=_utcnow(),
                )
            )
            await session.commit()

    async def rename(self, conversation_id: str, title: str) -> None:
        async with self._sf() as session:
            await session.execute(
                update(axora_conversations)
                .where(axora_conversations.c.id == conversation_id)
                .values(title=title[:160], updated_at=_utcnow())
            )
            await session.commit()

    async def delete(self, conversation_id: str) -> None:
        async with self._sf() as session:
            async with session.begin():
                await session.execute(
                    delete(axora_messages).where(
                        axora_messages.c.conversation_id == conversation_id
                    )
                )
                await session.execute(
                    delete(axora_conversations).where(
                        axora_conversations.c.id == conversation_id
                    )
                )

    async def unsummarized_beyond_window(self, conversation_id: str) -> int:
        """Count of messages older than the verbatim window not yet summarized."""
        win = settings.AGENT_HISTORY_WINDOW
        stmt = text(
            """
            SELECT COUNT(*) FROM axora_messages m
            JOIN (
              SELECT MAX(seq) AS max_seq FROM axora_messages
              WHERE conversation_id = :cid
            ) t ON 1=1
            JOIN axora_conversations c ON c.id = :cid
            WHERE m.conversation_id = :cid
              AND m.seq > COALESCE(c.summary_seq, 0)
              AND m.seq <= t.max_seq - :win
            """
        )
        async with self._sf() as session:
            result = await session.execute(stmt, {"cid": conversation_id, "win": win})
            return int(result.scalar() or 0)

    async def messages_for_summary(
        self, conversation_id: str, after_seq: int, limit: int
    ) -> list[MessageRecord]:
        stmt = (
            select(axora_messages)
            .where(
                axora_messages.c.conversation_id == conversation_id,
                axora_messages.c.seq > after_seq,
            )
            .order_by(axora_messages.c.seq.asc())
            .limit(limit)
        )
        async with self._sf() as session:
            rows = (await session.execute(stmt)).all()
        return [_row_to_message(r) for r in rows]

    async def set_summary(
        self, conversation_id: str, summary: str, through_seq: int, count: int
    ) -> None:
        async with self._sf() as session:
            await session.execute(
                update(axora_conversations)
                .where(axora_conversations.c.id == conversation_id)
                .values(
                    summary=summary,
                    summary_seq=through_seq,
                    summarized_count=count,
                    updated_at=_utcnow(),
                )
            )
            await session.commit()


# ---------------------------------------------------------------------------
# In-memory implementation (legacy mode / evals)
# ---------------------------------------------------------------------------


class _MemConversation:
    def __init__(self, cid: str) -> None:
        self.meta = ConversationMeta(
            id=cid,
            created_at=_utcnow().isoformat(),
            updated_at=_utcnow().isoformat(),
        )
        self.messages: list[MessageRecord] = []
        self._seq = 0


class InMemoryConversationStore:
    """Dict-backed store — drop-in replacement for the old repository."""

    def __init__(self) -> None:
        self._convs: dict[str, _MemConversation] = {}

    async def get_or_create(
        self, conversation_id: str | None, first_user_message: str | None = None
    ) -> ConversationMeta:
        if conversation_id and conversation_id in self._convs:
            return self._convs[conversation_id].meta
        cid = conversation_id or str(uuid.uuid4())
        conv = _MemConversation(cid)
        if first_user_message:
            conv.meta.title = _auto_title(first_user_message)
        self._convs[cid] = conv
        return conv.meta

    async def get_conversation(self, conversation_id: str) -> ConversationMeta | None:
        conv = self._convs.get(conversation_id)
        return conv.meta if conv else None

    async def append(
        self,
        conversation_id: str,
        role: str,
        content: str,
        view_type: str | None = None,
        view_data: Any | None = None,
    ) -> MessageRecord:
        conv = self._convs.get(conversation_id)
        if conv is None:
            conv = _MemConversation(conversation_id)
            self._convs[conversation_id] = conv
        conv._seq += 1
        rec = MessageRecord(
            id=str(uuid.uuid4()),
            seq=conv._seq,
            role=role,
            content=content,
            view_type=view_type,
            view_data=view_data,
            tokens_estimate=_estimate_tokens(content),
            created_at=_utcnow().isoformat(),
        )
        conv.messages.append(rec)
        conv.meta.message_count += 1
        conv.meta.updated_at = _utcnow().isoformat()
        if conv.meta.title is None and role == "user":
            conv.meta.title = _auto_title(content)
        return rec

    async def list_conversations(
        self, cursor: str | None = None, limit: int = 50
    ) -> tuple[list[ConversationMeta], str | None]:
        convs = sorted(
            (c.meta for c in self._convs.values() if c.meta.status == "active"),
            key=lambda m: m.updated_at,
            reverse=True,
        )
        cur = _decode_cursor(cursor)
        if cur:
            try:
                cur_updated, cur_id = cur.split("|", 1)
                convs = [
                    m for m in convs
                    if m.updated_at < cur_updated or (m.updated_at == cur_updated and m.id < cur_id)
                ]
            except ValueError:
                pass
        items = convs[:limit]
        next_cursor = None
        if len(convs) > limit and items:
            last = items[-1]
            next_cursor = _encode_cursor(f"{last.updated_at}|{last.id}")
        return items, next_cursor

    async def list_messages(
        self, conversation_id: str, cursor: str | None = None, limit: int = 100
    ) -> tuple[list[MessageRecord], str | None]:
        conv = self._convs.get(conversation_id)
        if conv is None:
            return [], None
        msgs = sorted(conv.messages, key=lambda m: m.seq)
        cur_seq = _decode_cursor(cursor)
        if cur_seq:
            try:
                msgs = [m for m in msgs if m.seq > int(cur_seq)]
            except ValueError:
                pass
        items = msgs[:limit]
        next_cursor = _encode_cursor(str(items[-1].seq)) if len(msgs) > limit and items else None
        return items, next_cursor

    async def context_for_agent(self, conversation_id: str) -> AgentContextWindow:
        conv = self._convs.get(conversation_id)
        records = list(conv.messages) if conv else []
        return _build_agent_window(
            records,
            conv.meta.summary if conv else None,
            max_messages=settings.AGENT_HISTORY_WINDOW,
            token_budget=settings.AGENT_HISTORY_TOKEN_BUDGET,
        )

    async def update_state(
        self,
        conversation_id: str,
        context_entity: str | None,
        known_entities: list[str],
    ) -> None:
        conv = self._convs.get(conversation_id)
        if conv is None:
            return
        conv.meta.context_entity = context_entity
        conv.meta.known_entities = list(known_entities or [])
        conv.meta.updated_at = _utcnow().isoformat()

    async def rename(self, conversation_id: str, title: str) -> None:
        conv = self._convs.get(conversation_id)
        if conv:
            conv.meta.title = title[:160]
            conv.meta.updated_at = _utcnow().isoformat()

    async def delete(self, conversation_id: str) -> None:
        self._convs.pop(conversation_id, None)

    async def unsummarized_beyond_window(self, conversation_id: str) -> int:
        conv = self._convs.get(conversation_id)
        if conv is None:
            return 0
        win = settings.AGENT_HISTORY_WINDOW
        max_seq = conv._seq
        return sum(
            1 for m in conv.messages
            if m.seq > conv.meta.summary_seq and m.seq <= max_seq - win
        )

    async def messages_for_summary(
        self, conversation_id: str, after_seq: int, limit: int
    ) -> list[MessageRecord]:
        conv = self._convs.get(conversation_id)
        if conv is None:
            return []
        return [m for m in conv.messages if m.seq > after_seq][:limit]

    async def set_summary(
        self, conversation_id: str, summary: str, through_seq: int, count: int
    ) -> None:
        conv = self._convs.get(conversation_id)
        if conv is None:
            return
        conv.meta.summary = summary
        conv.meta.summary_seq = through_seq
        conv.meta.summarized_count = count
        conv.meta.updated_at = _utcnow().isoformat()
