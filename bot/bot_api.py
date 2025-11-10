"""Модуль для работы с Telegram Bot API из веб-панели."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from telegram import Bot, ChatPermissions
from telegram.error import BadRequest, TelegramError

if TYPE_CHECKING:
    from .config import BotSettings

logger = logging.getLogger(__name__)


class BotAPI:
    """Класс для работы с Telegram Bot API из веб-панели."""

    def __init__(self, settings: BotSettings) -> None:
        self.settings = settings
        self._bot: Bot | None = None

    async def get_bot(self) -> Bot:
        """Получает экземпляр бота (ленивая инициализация)."""
        if self._bot is None:
            self._bot = Bot(token=self.settings.token)
        return self._bot

    async def ban_user(self, chat_id: int, user_id: int, reason: str = "") -> dict:
        """Банит пользователя в чате."""
        try:
            bot = await self.get_bot()
            await bot.ban_chat_member(chat_id=chat_id, user_id=user_id)
            return {"success": True, "message": f"Пользователь {user_id} забанен"}
        except BadRequest as e:
            logger.error(f"Error banning user {user_id}: {e}")
            return {"success": False, "message": f"Ошибка бана: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error banning user {user_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def unban_user(self, chat_id: int, user_id: int) -> dict:
        """Разбанивает пользователя в чате."""
        try:
            bot = await self.get_bot()
            await bot.unban_chat_member(chat_id=chat_id, user_id=user_id, only_if_banned=True)
            return {"success": True, "message": f"Пользователь {user_id} разбанен"}
        except BadRequest as e:
            logger.error(f"Error unbanning user {user_id}: {e}")
            return {"success": False, "message": f"Ошибка разбана: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error unbanning user {user_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def mute_user(self, chat_id: int, user_id: int, until_date: int | None = None) -> dict:
        """Мутит пользователя в чате."""
        try:
            bot = await self.get_bot()
            permissions = ChatPermissions(can_send_messages=False)
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=user_id,
                permissions=permissions,
                until_date=until_date,
            )
            return {"success": True, "message": f"Пользователь {user_id} замучен"}
        except BadRequest as e:
            logger.error(f"Error muting user {user_id}: {e}")
            return {"success": False, "message": f"Ошибка мута: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error muting user {user_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def unmute_user(self, chat_id: int, user_id: int) -> dict:
        """Размучивает пользователя в чате."""
        try:
            bot = await self.get_bot()
            permissions = ChatPermissions(
                can_send_messages=True,
                can_send_media_messages=True,
                can_send_polls=True,
                can_send_other_messages=True,
                can_add_web_page_previews=True,
                can_change_info=False,
                can_invite_users=True,
                can_pin_messages=False,
            )
            await bot.restrict_chat_member(
                chat_id=chat_id,
                user_id=user_id,
                permissions=permissions,
            )
            return {"success": True, "message": f"Пользователь {user_id} размучен"}
        except BadRequest as e:
            logger.error(f"Error unmuting user {user_id}: {e}")
            return {"success": False, "message": f"Ошибка размута: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error unmuting user {user_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def send_message(self, chat_id: int, text: str, parse_mode: str = "HTML") -> dict:
        """Отправляет сообщение в чат."""
        try:
            bot = await self.get_bot()
            message = await bot.send_message(chat_id=chat_id, text=text, parse_mode=parse_mode)
            return {
                "success": True,
                "message": "Сообщение отправлено",
                "message_id": message.message_id,
            }
        except BadRequest as e:
            logger.error(f"Error sending message to chat {chat_id}: {e}")
            return {"success": False, "message": f"Ошибка отправки: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error sending message to chat {chat_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def get_chat_member(self, chat_id: int, user_id: int) -> dict:
        """Получает информацию о пользователе в чате."""
        try:
            bot = await self.get_bot()
            member = await bot.get_chat_member(chat_id=chat_id, user_id=user_id)
            return {
                "success": True,
                "user": {
                    "id": member.user.id,
                    "first_name": member.user.first_name,
                    "last_name": member.user.last_name,
                    "username": member.user.username,
                    "full_name": member.user.full_name,
                },
                "status": member.status.value,
            }
        except BadRequest as e:
            logger.error(f"Error getting chat member {user_id} in chat {chat_id}: {e}")
            return {"success": False, "message": f"Ошибка получения информации: {str(e)}"}
        except Exception as e:
            logger.error(
                f"Unexpected error getting chat member {user_id} in chat {chat_id}: {e}",
                exc_info=True,
            )
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def get_chat(self, chat_id: int) -> dict:
        """Получает информацию о чате."""
        try:
            bot = await self.get_bot()
            chat = await bot.get_chat(chat_id=chat_id)
            return {
                "success": True,
                "chat": {
                    "id": chat.id,
                    "title": chat.title,
                    "type": chat.type.value,
                    "username": chat.username,
                },
            }
        except BadRequest as e:
            logger.error(f"Error getting chat {chat_id}: {e}")
            return {"success": False, "message": f"Ошибка получения информации: {str(e)}"}
        except Exception as e:
            logger.error(f"Unexpected error getting chat {chat_id}: {e}", exc_info=True)
            return {"success": False, "message": f"Неожиданная ошибка: {str(e)}"}

    async def get_user_info(self, user_id: int) -> dict:
        """Получает информацию о пользователе по его ID."""
        try:
            bot = await self.get_bot()
            # Пытаемся получить информацию о пользователе напрямую
            # Это работает если бот когда-либо общался с пользователем
            try:
                chat = await bot.get_chat(chat_id=user_id)
                return {
                    "success": True,
                    "user": {
                        "id": chat.id,
                        "first_name": getattr(chat, "first_name", None),
                        "last_name": getattr(chat, "last_name", None),
                        "username": getattr(chat, "username", None),
                        "full_name": getattr(chat, "full_name", None),
                    },
                }
            except Exception:
                # Если не получилось, возвращаем только ID
                return {
                    "success": True,
                    "user": {
                        "id": user_id,
                        "first_name": None,
                        "last_name": None,
                        "username": None,
                        "full_name": f"User {user_id}",
                    },
                }
        except Exception as e:
            logger.error(f"Error getting user info {user_id}: {e}")
            return {
                "success": False,
                "message": f"Ошибка получения информации: {str(e)}",
                "user": {
                    "id": user_id,
                    "username": None,
                    "full_name": f"User {user_id}",
                },
            }

    async def close(self) -> None:
        """Закрывает соединение с ботом."""
        if self._bot:
            try:
                await self._bot.close()
            except Exception as e:
                logger.error(f"Error closing bot: {e}")
            finally:
                self._bot = None






