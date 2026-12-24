"""Chatbot business logic services."""

from typing import Any

from loguru import logger
from sqlalchemy.orm import Session

from app.audit.services import record_audit, snapshot
from app.chatbots.models import Chatbot
from app.chatbots.schemas import ChatbotCreate, ChatbotUpdate
from app.common.db.stale import ensure_not_stale
from app.common.exceptions import ConflictException, ErrorCode, NotFoundException


class ChatbotService:
    """Chatbot business logic service."""

    def __init__(self, db: Session):
        self.db = db

    def list_chatbots(self, skip: int = 0, limit: int = 100) -> list[Chatbot]:
        logger.debug(f"[Service] Listing chatbots - skip: {skip}, limit: {limit}")
        chatbots = self.db.query(Chatbot).order_by(Chatbot.id.desc()).offset(skip).limit(limit).all()
        logger.info(f"[Service] Retrieved {len(chatbots)} chatbots")
        return chatbots

    def get_chatbot(self, chatbot_id: int) -> Chatbot:
        logger.debug(f"[Service] Getting chatbot - chatbot_id: {chatbot_id}")
        chatbot = self.db.query(Chatbot).filter(Chatbot.id == chatbot_id).first()
        if not chatbot:
            raise NotFoundException(f"Chatbot with id {chatbot_id} not found")
        return chatbot

    def create_chatbot(self, data: ChatbotCreate, actor: str | None = None) -> Chatbot:
        logger.info(f"[Service] Creating chatbot - name: {data.name}")
        existing = self.db.query(Chatbot).filter(Chatbot.name == data.name).first()
        if existing:
            raise ConflictException(
                f"Chatbot with name '{data.name}' already exists", reason=ErrorCode.CHATBOT_NAME_TAKEN
            )

        chatbot = Chatbot(
            name=data.name,
            description=data.description,
            system_prompt=data.system_prompt,
            is_active=data.is_active,
        )
        self.db.add(chatbot)
        self.db.flush()  # 取得 id 給稽核紀錄;稽核與資料在同一個交易 commit
        self._audit("create", chatbot, after=snapshot(chatbot), actor=actor)
        self.db.commit()
        self.db.refresh(chatbot)
        return chatbot

    def update_chatbot(self, chatbot_id: int, data: ChatbotUpdate, actor: str | None = None) -> Chatbot:
        # 鎖住該列再比對;populate_existing 讓已在 session 裡的物件也重讀最新值
        chatbot = self.db.get(Chatbot, chatbot_id, with_for_update=True, populate_existing=True)
        if not chatbot:
            raise NotFoundException(f"Chatbot with id {chatbot_id} not found")
        ensure_not_stale(chatbot.updated_at, data.expected_updated_at)
        before = snapshot(chatbot)
        if data.name is not None:
            existing = self.db.query(Chatbot).filter(Chatbot.name == data.name, Chatbot.id != chatbot_id).first()
            if existing:
                raise ConflictException(
                    f"Chatbot with name '{data.name}' already exists", reason=ErrorCode.CHATBOT_NAME_TAKEN
                )
            chatbot.name = data.name
        if data.description is not None:
            chatbot.description = data.description
        if data.system_prompt is not None:
            chatbot.system_prompt = data.system_prompt
        if data.is_active is not None:
            chatbot.is_active = data.is_active
        self._audit("update", chatbot, before=before, after=snapshot(chatbot), actor=actor)
        self.db.commit()
        return chatbot

    def delete_chatbot(self, chatbot_id: int, actor: str | None = None) -> bool:
        chatbot = self.get_chatbot(chatbot_id)
        self._audit("delete", chatbot, before=snapshot(chatbot), actor=actor)
        self.db.delete(chatbot)
        self.db.commit()
        return True

    def _audit(self, action: str, chatbot: Chatbot, **kwargs: Any) -> None:
        record_audit(
            self.db, action=action, target_type="Chatbot", target_id=chatbot.id, target_label=chatbot.name, **kwargs
        )
