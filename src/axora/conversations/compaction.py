"""AX-13 H4 — Rolling summarization of old conversation messages.

When the number of unsummarized messages older than the verbatim
window exceeds COMPACTION_THRESHOLD, a background task asks a cheap
LLM (flash-lite) to merge them into the conversation's rolling
summary. The watermark `summary_seq` makes the operation idempotent:
a crash simply retries on the next trigger.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from axora.config import settings
from axora.conversations.store import ConversationStore, MessageRecord

logger = logging.getLogger("axora.conversations.compaction")

# One compaction at a time per conversation, per process.
_locks: dict[str, asyncio.Lock] = {}


def _lock_for(conversation_id: str) -> asyncio.Lock:
    lock = _locks.get(conversation_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[conversation_id] = lock
    return lock


def _format_messages(messages: list[MessageRecord]) -> str:
    lines = []
    for m in messages:
        role = "Utilisateur" if m.role == "user" else "Axora"
        content = m.content if len(m.content) <= 2000 else m.content[:2000] + "…"
        lines.append(f"{role}: {content}")
    return "\n".join(lines)


async def _summarize(
    llm_adapter: Any,
    previous_summary: str | None,
    messages: list[MessageRecord],
) -> str | None:
    prompt = (
        "Tu résumes une conversation entre un utilisateur et un assistant métier "
        "(Axora). Produis un résumé structuré en français, 12 lignes maximum, "
        "faits uniquement :\n"
        "- Objectif global de l'utilisateur\n"
        "- Données/entités créées, consultées ou modifiées\n"
        "- Décisions et confirmations importantes\n"
        "- Échéances, montants, actions en cours\n\n"
        f"Résumé précédent : {previous_summary or 'aucun'}\n\n"
        "Nouveaux échanges à intégrer :\n"
        f"{_format_messages(messages)}\n\n"
        "Réponds UNIQUEMENT avec le résumé, sans préambule."
    )
    try:
        # Routage par tâche : 'compaction' peut pointer vers un modèle
        # économique ; les adaptateurs sans decide_for_task gardent decide().
        decide_for_task = getattr(llm_adapter, "decide_for_task", None)
        if decide_for_task is not None:
            decision = await decide_for_task("compaction", prompt)
        else:
            decision = await llm_adapter.decide(prompt)
        content = getattr(decision, "content", None)
        if content and content.strip():
            return content.strip()[:4000]
    except Exception:
        logger.warning("compaction: LLM summarize failed", exc_info=True)
    return None


async def compact_conversation(
    store: ConversationStore,
    conversation_id: str,
    llm_adapter: Any,
) -> bool:
    """Summarize unsummarized messages older than the window. Returns True if updated."""
    async with _lock_for(conversation_id):
        meta = await store.get_conversation(conversation_id)
        if meta is None:
            return False
        pending = await store.unsummarized_beyond_window(conversation_id)
        if pending <= settings.COMPACTION_THRESHOLD:
            return False

        # Messages strictly after the current watermark, oldest first.
        messages = await store.messages_for_summary(
            conversation_id, after_seq=meta.summary_seq, limit=settings.COMPACTION_BATCH
        )
        # Only summarize what is already outside the verbatim window:
        # drop the tail that may still be shown verbatim.
        if len(messages) > settings.AGENT_HISTORY_WINDOW:
            messages = messages[: -settings.AGENT_HISTORY_WINDOW]
        if not messages:
            return False

        new_summary = await _summarize(llm_adapter, meta.summary, messages)
        if not new_summary:
            return False

        through_seq = messages[-1].seq
        count = meta.summarized_count + len(messages)
        await store.set_summary(conversation_id, new_summary, through_seq, count)
        logger.info(
            "compaction: conversation %s summarized through seq %s (%d msgs)",
            conversation_id, through_seq, len(messages),
        )
        return True


def schedule_compaction(
    store: ConversationStore,
    conversation_id: str,
    llm_adapter: Any,
) -> None:
    """Fire-and-forget compaction check after a chat turn."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.create_task(_safe_compact(store, conversation_id, llm_adapter))


async def _safe_compact(store, conversation_id, llm_adapter) -> None:
    try:
        await compact_conversation(store, conversation_id, llm_adapter)
    except Exception:
        logger.warning("compaction: unexpected failure for %s", conversation_id, exc_info=True)
