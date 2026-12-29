import datetime
import uuid
from typing import Any
from pydantic import BaseModel, Field


class ConversationMessage(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    role: str  # "user", "assistant", "system", "tool"
    content: str
    timestamp: str = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())


class ConversationSession(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    owner_id: str | None = None  # account_id en mode SaaS — cloisonne les conversations
    messages: list[ConversationMessage] = Field(default_factory=list)
    context_entity: str | None = None
    known_entities: list[str] = Field(default_factory=list)
    created_at: str = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())
    updated_at: str = Field(default_factory=lambda: datetime.datetime.now(datetime.timezone.utc).isoformat())


class ConversationRepository:
    """In-memory and persistent conversation session repository.

    AX-12 : les sessions sont cloisonnées par `owner_id` (account_id).
    Sans owner (mode legacy mono-tenant / evals), comportement inchangé.
    """

    def __init__(self) -> None:
        self._sessions: dict[str, ConversationSession] = {}

    @staticmethod
    def _key(session_id: str, owner_id: str | None) -> str:
        return f"{owner_id or '_'}::{session_id}"

    def get_or_create_session(self, session_id: str | None = None, owner_id: str | None = None) -> ConversationSession:
        if session_id:
            existing = self._sessions.get(self._key(session_id, owner_id))
            if existing is not None:
                return existing
            # Un session_id fourni par un autre owner est traité comme inconnu.

        new_session = ConversationSession(id=session_id or str(uuid.uuid4()), owner_id=owner_id)
        self._sessions[self._key(new_session.id, owner_id)] = new_session
        return new_session

    def _resolve(self, session_id: str, owner_id: str | None) -> ConversationSession:
        key = self._key(session_id, owner_id)
        if key not in self._sessions:
            raise KeyError(session_id)
        return self._sessions[key]

    def add_message(self, session_id: str, role: str, content: str, owner_id: str | None = None) -> ConversationMessage:
        session = self.get_or_create_session(session_id, owner_id=owner_id)
        msg = ConversationMessage(role=role, content=content)
        session.messages.append(msg)
        session.updated_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        return msg

    def get_history_for_agent(self, session_id: str, owner_id: str | None = None) -> list[dict[str, str]]:
        session = self._resolve(session_id, owner_id) if owner_id else self.get_or_create_session(session_id)
        return [{"role": msg.role, "content": msg.content} for msg in session.messages]

    def get_session(self, session_id: str, owner_id: str | None = None) -> ConversationSession | None:
        return self._sessions.get(self._key(session_id, owner_id))


# Global conversation repository singleton
conversation_repo = ConversationRepository()
