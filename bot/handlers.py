from __future__ import annotations

import asyncio
import logging
import random
import re
import traceback as tb
from datetime import datetime, timedelta, timezone
from functools import wraps
from typing import Callable, TypeVar

from telegram import ChatPermissions, Dice, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatMemberStatus, DiceEmoji, ParseMode
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut
from telegram.ext import (Application, CallbackContext, CallbackQueryHandler,
                          ChatMemberHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

from .config import BotSettings
from .database import ModerationDatabase
from .economy_db import EconomyDatabase
from .games import (
    active_games, get_alive_players, join_mafia_game, leave_mafia_game,
    MafiaGame, process_day_phase, process_night_phase, process_voting_phase,
    sheriff_check_player, start_mafia_game, start_mafia_round, vote_kick_player,
    vote_mafia_kill, doctor_protect_player, MafiaRole
)
from .utils_commands import (
    convert_currency, flip_coin, generate_password, generate_random_number,
    get_random_advice, get_random_fact, get_random_quiz, get_weather,
    roll_dice, calculate_hash
)

logger = logging.getLogger(__name__)

F = TypeVar("F", bound=Callable)

# Rate limiting для защиты от флуда
_rate_limit_cache: dict[tuple[int, int, str], float] = {}  # (user_id, chat_id, command): timestamp
_rate_limit_lock = asyncio.Lock()
RATE_LIMIT_SECONDS = 2  # Минимальный интервал между командами (2 секунды)

# Уровни администраторов
ADMIN_LEVEL_USER = 0  # Обычный пользователь
ADMIN_LEVEL_MODERATOR = 1  # Модератор (может мутить)
ADMIN_LEVEL_SENIOR_MODERATOR = 2  # Старший модератор (может банить, мутить)
ADMIN_LEVEL_ADMIN = 3  # Администратор (все права модерации)
ADMIN_LEVEL_SUPERUSER = 4  # Суперпользователь (нельзя понизить, может управлять уровнями)

LEVEL_NAMES = {
    ADMIN_LEVEL_USER: "👤 Пользователь",
    ADMIN_LEVEL_MODERATOR: "🛡️ Модератор",
    ADMIN_LEVEL_SENIOR_MODERATOR: "⭐ Старший модератор",
    ADMIN_LEVEL_ADMIN: "👑 Администратор",
    ADMIN_LEVEL_SUPERUSER: "🌟 Суперпользователь",
}


async def handle_error(
    error: Exception,
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    command_name: str | None = None,
) -> str:
    """
    Обрабатывает ошибку: сохраняет в базу данных и возвращает текст для цитаты.
    """
    error_type = type(error).__name__
    error_message = str(error)
    traceback_text = "".join(tb.format_exception(type(error), error, error.__traceback__))

    user_id = update.effective_user.id if update.effective_user else None
    chat_id = update.effective_chat.id if update.effective_chat else None

    try:
        db: ModerationDatabase = context.application.bot_data.get("db")
        if db:
            error_id = await db.log_error(
                error_type=error_type,
                error_message=error_message,
                command=command_name,
                user_id=user_id,
                chat_id=chat_id,
                traceback=traceback_text,
            )
        else:
            error_id = None
    except Exception as e:
        logger.error(f"Failed to log error to database: {e}")
        error_id = None

    logger.error(f"Error in command {command_name}: {error_type}: {error_message}", exc_info=error)

    # Формируем текст для цитаты
    # Обрезаем сообщение об ошибке до 2000 символов, чтобы избежать "Message is too long"
    max_error_length = 2000
    truncated_message = error_message[:max_error_length] if len(error_message) > max_error_length else error_message
    if len(error_message) > max_error_length:
        truncated_message += "..."
    
    error_text = f"⚠️ <b>Ошибка # {error_id if error_id else '?'}</b>\n"
    error_text += f"🔴 <code>{error_type}</code>\n"
    error_text += f"📝 {truncated_message}"

    return error_text


def rate_limit(seconds: float = RATE_LIMIT_SECONDS):
    """
    Декоратор для защиты от флуда (rate limiting).
    Ограничивает частоту вызовов команд/обработчиков.
    """
    def decorator(func: F) -> F:
        @wraps(func)
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            user = update.effective_user
            chat = update.effective_chat
            
            if not user or not chat:
                await func(update, context)
                return
            
            # Superusers и боты не ограничиваются
            settings: BotSettings = context.application.bot_data.get("settings")
            if settings and user.id in settings.superuser_ids:
                await func(update, context)
                return
            
            if user.is_bot:
                await func(update, context)
                return
            
            user_id = user.id
            chat_id = chat.id
            current_time = datetime.now().timestamp()
            
            # Для callback queries используем callback_data для более точного rate limiting
            query = update.callback_query
            if query and query.data:
                # Используем callback_data для callback'ов
                command_name = query.data.split("_")[0] if "_" in query.data else query.data
                # Для profile_refresh используем полный callback_data, чтобы ограничить обновления профиля
                if query.data.startswith("profile_refresh_"):
                    command_name = query.data  # Полный callback_data для профиля
                elif query.data.startswith("quick_"):
                    command_name = query.data  # Полный callback_data для quick actions
            else:
                command_name = func.__name__
            
            cache_key = (user_id, chat_id, command_name)
            
            async with _rate_limit_lock:
                last_call_time = _rate_limit_cache.get(cache_key, 0)
                time_since_last_call = current_time - last_call_time
                
                if time_since_last_call < seconds:
                    # Слишком часто, игнорируем
                    remaining = seconds - time_since_last_call
                    logger.debug(f"Rate limit hit for {command_name} by user {user_id} in chat {chat_id}, wait {remaining:.1f}s")
                    
                    # Для callback queries отвечаем, но не выполняем действие
                    if query:
                        try:
                            await query.answer(f"⏳ Подождите {int(remaining) + 1} сек. перед следующим действием", show_alert=True)
                        except Exception:
                            pass
                    # Для команд просто игнорируем (не отправляем сообщение, чтобы не спамить)
                    return
                
                # Обновляем время последнего вызова
                _rate_limit_cache[cache_key] = current_time
                
                # Очищаем старые записи (старше 1 часа) периодически
                if len(_rate_limit_cache) > 10000:
                    cutoff_time = current_time - 3600
                    # Создаём новый словарь с актуальными записями
                    old_cache = _rate_limit_cache.copy()
                    _rate_limit_cache.clear()
                    _rate_limit_cache.update({
                        k: v for k, v in old_cache.items()
                        if v > cutoff_time
                    })
            
            await func(update, context)
        return wrapper  # type: ignore
    return decorator


def filter_old_messages(func: F) -> F:
    """
    Декоратор для фильтрации старых сообщений (отправленных до запуска бота).
    """
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        # Получаем время запуска бота
        bot_start_time = context.bot_data.get("bot_start_time")
        if bot_start_time:
            # Получаем время сообщения
            message = update.effective_message
            if message and message.date:
                message_time = message.date.timestamp()
                # Если сообщение старше времени запуска, игнорируем его
                if message_time < bot_start_time:
                    logger.debug(f"Ignoring old message from {message_time} (bot started at {bot_start_time})")
                    return
            
            # Для callback queries проверяем время исходного сообщения
            query = update.callback_query
            if query and query.message and query.message.date:
                message_time = query.message.date.timestamp()
                if message_time < bot_start_time:
                    logger.debug(f"Ignoring old callback query from {message_time} (bot started at {bot_start_time})")
                    try:
                        await query.answer("⏰ Бот был перезапущен. Пожалуйста, используйте команду заново.", show_alert=True)
                    except Exception:
                        pass
                    return
        
        await func(update, context)
    return wrapper  # type: ignore


def error_handler(command_name: str | None = None):
    """
    Декоратор для обработки ошибок в командах.
    Сохраняет ошибку в базу и добавляет её в конец сообщения как цитату.
    """

    def decorator(func: F) -> F:
        @wraps(func)
        @rate_limit()
        @filter_old_messages
        async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            try:
                await func(update, context)
            except Exception as e:
                cmd_name = command_name or func.__name__.replace("cmd_", "")
                error_quote = await handle_error(e, update, context, cmd_name)

                # Пытаемся отправить сообщение с ошибкой с обработкой сетевых ошибок
                message = update.effective_message
                if message:
                    error_msg = None
                    max_retries = 3
                    for attempt in range(max_retries):
                        try:
                            error_msg = await message.reply_html(
                                f"❌ <b>Произошла ошибка при выполнении команды</b>\n\n"
                                f"Попробуйте позже или обратитесь к администратору.\n\n"
                                f"<blockquote>{error_quote}</blockquote>",
                                quote=True,
                            )
                            # Успешно отправили, выходим из цикла
                            break
                        except (NetworkError, TimedOut) as network_err:
                            if attempt < max_retries - 1:
                                await asyncio.sleep(1 * (attempt + 1))
                                continue
                            else:
                                logger.error(f"Не удалось отправить сообщение об ошибке после {max_retries} попыток: {network_err}")
                                # Пытаемся отправить простое текстовое сообщение
                                try:
                                    error_msg = await message.reply_text(
                                        "❌ Произошла ошибка при выполнении команды. Попробуйте позже.",
                                        quote=True,
                                    )
                                except Exception:
                                    pass
                                break
                        except RetryAfter as retry_err:
                            await asyncio.sleep(retry_err.retry_after)
                            continue
                        except BadRequest as bad_request:
                            # Игнорируем ошибку "Message is too long" - не показываем её пользователю
                            if "Message is too long" in str(bad_request):
                                logger.debug(f"Error message too long, skipping display: {bad_request}")
                            else:
                                logger.error(f"Failed to send error message: {bad_request}")
                            break
                        except Exception as send_err:
                            logger.error(f"Ошибка при отправке сообщения об ошибке: {send_err}", exc_info=True)
                            break
                    
                    # Удаляем сообщение об ошибке через 30 секунд, если оно было отправлено
                    if error_msg:
                        async def delete_error_message():
                            try:
                                await asyncio.sleep(30)
                                await error_msg.delete()
                            except Exception as delete_error:
                                logger.debug(f"Failed to delete error message: {delete_error}")
                        
                        # Запускаем задачу удаления в фоне
                        # Используем context.application для создания задачи, если доступно
                        if hasattr(context.application, 'create_task'):
                            context.application.create_task(delete_error_message())
                        else:
                            asyncio.create_task(delete_error_message())

        return wrapper  # type: ignore

    return decorator


async def safe_reply_html(
    message,
    text: str,
    reply_markup=None,
    quote: bool = False,
    max_retries: int = 3
) -> bool:
    """
    Безопасная отправка HTML сообщения с обработкой сетевых ошибок.
    Возвращает True если сообщение было успешно отправлено, False в противном случае.
    """
    for attempt in range(max_retries):
        try:
            await message.reply_html(
                text,
                reply_markup=reply_markup,
                quote=quote
            )
            return True
        except (NetworkError, TimedOut) as network_err:
            if attempt < max_retries - 1:
                await asyncio.sleep(1 * (attempt + 1))
                continue
            else:
                logger.error(f"Не удалось отправить сообщение после {max_retries} попыток: {network_err}")
                # Пытаемся отправить простое текстовое сообщение
                try:
                    # Убираем HTML теги для простого текста
                    simple_text = re.sub(r'<[^>]+>', '', text)
                    simple_text = simple_text[:500]  # Ограничиваем длину
                    await message.reply_text(
                        simple_text or "❌ Произошла ошибка при отправке сообщения. Попробуйте позже.",
                        quote=quote
                    )
                except Exception:
                    pass
                return False
        except RetryAfter as retry_err:
            await asyncio.sleep(retry_err.retry_after)
            continue
        except Exception as e:
            logger.error(f"Ошибка при отправке сообщения: {e}", exc_info=True)
            return False
    return False


async def safe_send_message(
    bot,
    chat_id: int,
    text: str,
    parse_mode=None,
    reply_markup=None,
    max_retries: int = 3
) -> bool:
    """
    Безопасная отправка сообщения через bot.send_message с обработкой сетевых ошибок.
    Возвращает True если сообщение было успешно отправлено, False в противном случае.
    """
    for attempt in range(max_retries):
        try:
            await bot.send_message(
                chat_id=chat_id,
                text=text,
                parse_mode=parse_mode,
                reply_markup=reply_markup
            )
            return True
        except (NetworkError, TimedOut) as network_err:
            if attempt < max_retries - 1:
                await asyncio.sleep(1 * (attempt + 1))
                continue
            else:
                logger.error(f"Не удалось отправить сообщение после {max_retries} попыток: {network_err}")
                return False
        except RetryAfter as retry_err:
            await asyncio.sleep(retry_err.retry_after)
            continue
        except Exception as e:
            logger.error(f"Ошибка при отправке сообщения: {e}", exc_info=True)
            return False
    return False


async def get_user_level(user_id: int, chat_id: int, context: ContextTypes.DEFAULT_TYPE) -> int:
    """Получает уровень пользователя (с учётом суперпользователей и Telegram админов)."""
    # Суперпользователи всегда имеют максимальный уровень
    if user_id in getattr(context.application, "superusers", set()):
        return ADMIN_LEVEL_SUPERUSER

    # Проверяем уровень в базе данных
    db: ModerationDatabase = context.application.bot_data["db"]
    level = await db.get_admin_level(user_id, chat_id)

    # Если уровень не установлен, проверяем Telegram админов
    if level == 0:
        try:
            member = await context.bot.get_chat_member(chat_id, user_id)
            if member.status == ChatMemberStatus.OWNER:
                return ADMIN_LEVEL_ADMIN
            elif member.status == ChatMemberStatus.ADMINISTRATOR:
                return ADMIN_LEVEL_SENIOR_MODERATOR
        except Exception:
            pass

    return level


async def get_user_id_from_input(
    update: Update, context: ContextTypes.DEFAULT_TYPE, arg_index: int = 0
) -> int | None:
    """
    Получает user_id из различных источников:
    1. Ответ на сообщение (reply_to_message)
    2. @username из аргументов
    3. user_id из аргументов
    
    Возвращает user_id или None если не удалось определить.
    """
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return None
    
    # Приоритет 1: Ответ на сообщение
    if message.reply_to_message and message.reply_to_message.from_user:
        return message.reply_to_message.from_user.id
    
    # Приоритет 2: Аргументы команды
    if context.args and len(context.args) > arg_index:
        arg = context.args[arg_index].strip()
        
        # Если это @username
        if arg.startswith("@"):
            username = arg[1:]  # Убираем @
            try:
                # Пытаемся найти пользователя в чате
                member = await context.bot.get_chat_member(chat.id, f"@{username}")
                return member.user.id
            except Exception:
                # Если не нашли в чате, пытаемся через get_chat
                try:
                    chat_info = await context.bot.get_chat(f"@{username}")
                    return chat_info.id
                except Exception:
                    return None
        
        # Если это число (user_id)
        try:
            return int(arg)
        except ValueError:
            return None
    
    return None


async def ensure_privileged(update: Update, context: ContextTypes.DEFAULT_TYPE, min_level: int = ADMIN_LEVEL_MODERATOR) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return False

    user_level = await get_user_level(user.id, chat.id, context)

    if user_level >= min_level:
        return True

    level_name = LEVEL_NAMES.get(min_level, f"Уровень {min_level}")
    await update.effective_message.reply_html(
        f"⚠️ <b>Доступ запрещён</b>\n\n"
        f"🔒 У вас недостаточно прав для использования этой команды.\n\n"
        f"📊 Ваш уровень: {LEVEL_NAMES.get(user_level, f'Уровень {user_level}')}\n"
        f"📈 Требуется: {level_name}\n\n"
        f"💡 Обратитесь к администратору для повышения уровня."
    )
    return False


async def send_private_notification(
    context: ContextTypes.DEFAULT_TYPE,
    user_id: int,
    message_text: str,
    chat_name: str | None = None,
) -> bool:
    """
    Отправляет уведомление пользователю в личные сообщения.
    
    Args:
        context: Контекст бота
        user_id: ID пользователя
        message_text: Текст уведомления
        chat_name: Название чата (опционально)
    
    Returns:
        True если сообщение отправлено успешно, False в противном случае
    """
    try:
        # Формируем полное сообщение
        full_message = message_text
        if chat_name:
            full_message = f"📢 <b>Уведомление из чата: {chat_name}</b>\n\n{message_text}"
        
        # Отправляем сообщение в личку
        await context.bot.send_message(
            chat_id=user_id,
            text=full_message,
            parse_mode=ParseMode.HTML,
        )
        return True
    except BadRequest as e:
        # Пользователь заблокировал бота или не может получить сообщения
        error_msg = str(e).lower()
        if "blocked" in error_msg or "chat not found" in error_msg or "bot was blocked" in error_msg:
            logger.debug(f"Не удалось отправить уведомление пользователю {user_id}: пользователь заблокировал бота")
        else:
            logger.warning(f"Ошибка при отправке уведомления пользователю {user_id}: {e}")
        return False
    except Exception as e:
        logger.warning(f"Неожиданная ошибка при отправке уведомления пользователю {user_id}: {e}")
        return False


def _build_mute_permissions() -> ChatPermissions:
    return ChatPermissions(can_send_messages=False)


def _build_default_permissions() -> ChatPermissions:
    return ChatPermissions(
        can_send_messages=True,
        can_send_media_messages=True,
        can_send_polls=True,
        can_send_other_messages=True,
        can_add_web_page_previews=True,
        can_change_info=False,
        can_invite_users=True,
        can_pin_messages=False,
    )


@error_handler("start")
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    user_name = user.first_name if user else "Пользователь"
    
    keyboard = [
        [
            InlineKeyboardButton("👤 Профиль", callback_data=f"profile_refresh_{user.id}"),
            InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
        ],
        [
            InlineKeyboardButton("📖 Помощь", callback_data="help_main"),
            InlineKeyboardButton("💼 Работа", callback_data="quick_work"),
        ],
        [
            InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
            InlineKeyboardButton("📊 Топ игроков", callback_data="quick_top"),
        ],
        [
            InlineKeyboardButton("🎮 Игры", callback_data="help_games"),
            InlineKeyboardButton("🎫 Мои тикеты", callback_data="quick_mytickets"),
        ],
        [
            InlineKeyboardButton("🛠️ Утилиты", callback_data="help_utils"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    welcome_text = (
        f"👋 <b>Привет, {user_name}!</b>\n\n"
        f"🛡️ <b>Я Страж Чата</b> — твой надёжный помощник в модерации и развлечениях!\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"✨ <b>Мои возможности:</b>\n\n"
        f"🔨 <b>Модерация:</b>\n"
        f"  • 🚫 Бан нарушителей\n"
        f"  • 🔇 Временный и бессрочный мут\n"
        f"  • 📋 Управление чёрным списком\n"
        f"  • 📊 Журнал всех действий\n\n"
        f"💰 <b>Экономика:</b>\n"
        f"  • 💼 Работа для заработка\n"
        f"  • 🎰 Казино с играми\n"
        f"  • 💸 Переводы между пользователями\n"
        f"  • 📊 Рейтинг богачей\n\n"
        f"🎮 <b>Развлечения:</b>\n"
        f"  • 🎭 Игра Мафия\n"
        f"  • ❓ Викторины\n"
        f"  • 🎲 Случайные числа и монетки\n\n"
        f"🎫 <b>Поддержка:</b>\n"
        f"  • Система тикетов\n"
        f"  • Быстрая связь с админами\n\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"💡 <b>Используй кнопки ниже для быстрого доступа!</b>\n"
        f"📝 Или напиши <code>/help</code> для полного списка команд"
    )
    
    await update.message.reply_html(
        welcome_text,
        reply_markup=reply_markup
    )


@error_handler("ban")
async def cmd_ban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_SENIOR_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для бана.\n\n"
            "💡 Примеры:\n"
            "• <code>/ban @username [причина]</code>\n"
            "• Ответьте на сообщение и напишите <code>/ban [причина]</code>"
        )
        return

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    # Причина: если был ответ, все аргументы - причина
    # Если был @username, причина начинается со второго аргумента
    if message.reply_to_message:
        reason = " ".join(context.args) if context.args else "Причина не указана"
    else:
        reason = " ".join(context.args[1:]) if len(context.args) > 1 else "Причина не указана"

    await context.bot.ban_chat_member(chat.id, target_id)
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.add_to_blacklist(target_id, reason)
    await db.increment_user_ban(target_id, chat.id)
    await db.log_action("ban", target_id, update.effective_user.id, reason)

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    # Создаём кнопку "Разбанить"
    keyboard = [[
        InlineKeyboardButton(
            "✅ Разбанить",
            callback_data=f"unban_user_{chat.id}_{target_id}"
        )
    ]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await message.reply_html(
        f"🚫 <b>Пользователь забанен</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📝 Причина: <i>{reason}</i>\n\n"
        f"☠️ Добавлен в чёрный список",
        reply_markup=reply_markup
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"🚫 <b>Вы были забанены</b>\n\n"
        f"📝 Причина: <i>{reason}</i>\n\n"
        f"☠️ Вы добавлены в чёрный список и не сможете вернуться в чат.",
        chat_title,
    )


@error_handler("unban")
async def cmd_unban(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_SENIOR_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    user_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not user_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для разбанивания.\n\n"
            "💡 Примеры:\n"
            "• <code>/unban @username</code>\n"
            "• Ответьте на сообщение пользователя и напишите <code>/unban</code>"
        )
        return

    try:
        target_user = await context.bot.get_chat_member(chat.id, user_id)
        user_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        user_name = f"ID {user_id}"
        username = None

    await context.bot.unban_chat_member(chat.id, user_id, only_if_banned=True)
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_from_blacklist(user_id)
    await db.log_action("unban", user_id, update.effective_user.id)

    username_text = f"@{username}" if username else f"<code>{user_id}</code>"
    await message.reply_html(
        f"✅ <b>Пользователь разбанен</b>\n\n"
        f"👤 <b>{user_name}</b>\n"
        f"🆔 {username_text}\n"
        f"♻️ Удалён из чёрного списка"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        user_id,
        f"✅ <b>Вы были разбанены</b>\n\n"
        f"♻️ Вы удалены из чёрного списка и можете вернуться в чат.",
        chat_title,
    )


@error_handler("mute")
async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            "• <code>/mute @username 60</code> — мут на 1 час\n"
            "• <code>/mute @username 0</code> — бессрочный мут\n"
            "• Ответьте на сообщение и напишите <code>/mute 60</code>"
        )
        return

    # Определяем индекс аргумента с длительностью
    # Если был ответ на сообщение, длительность - первый аргумент (индекс 0)
    # Если был @username, длительность - второй аргумент (индекс 1)
    duration_arg_index = 0 if message.reply_to_message else 1

    if len(context.args) <= duration_arg_index:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "⏱️ Укажите длительность мута в минутах.\n\n"
            "💡 Примеры:\n"
            "• <code>/mute @username 60</code> — мут на 1 час\n"
            "• <code>/mute @username 0</code> — бессрочный мут\n"
            "• Ответьте на сообщение и напишите <code>/mute 60</code>"
        )
        return

    try:
        minutes = int(context.args[duration_arg_index])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Длительность должна быть числом минут."
        )
        return

    # Причина начинается со следующего аргумента после длительности
    reason_start_index = duration_arg_index + 1
    reason = " ".join(context.args[reason_start_index:]) if len(context.args) > reason_start_index else "Причина не указана"

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    until_date = None
    if minutes > 0:
        until_dt = datetime.now(timezone.utc) + timedelta(minutes=minutes)
        until_date = until_dt

    await context.bot.restrict_chat_member(
        chat.id,
        target_id,
        permissions=_build_mute_permissions(),
        until_date=until_date,
    )

    db: ModerationDatabase = context.application.bot_data["db"]
    timestamp = int(until_date.timestamp()) if until_date else None
    await db.add_mute(target_id, chat.id, timestamp)
    await db.increment_user_mute(target_id, chat.id)
    await db.log_action("mute", target_id, update.effective_user.id, f"{minutes}m | {reason}")

    if timestamp:
        context.job_queue.run_once(
            callback=unmute_job,
            when=until_date,
            name=f"unmute:{chat.id}:{target_id}",
            data={"chat_id": chat.id, "user_id": target_id},
        )

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    duration_text = f"{minutes} мин." if minutes > 0 else "бессрочно"
    
    # Создаём кнопку "Размутить"
    keyboard = [[
        InlineKeyboardButton(
            "🔊 Размутить",
            callback_data=f"unmute_user_{chat.id}_{target_id}"
        )
    ]]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await message.reply_html(
        f"🔇 <b>Пользователь замьючен</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"⏱️ Длительность: <b>{duration_text}</b>\n"
        f"📝 Причина: <i>{reason}</i>",
        reply_markup=reply_markup
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    if minutes > 0:
        hours = minutes // 60
        mins = minutes % 60
        time_text = f"{hours} ч. {mins} мин." if hours > 0 else f"{minutes} мин."
        notification_text = (
            f"🔇 <b>Вы были замьючены</b>\n\n"
            f"⏱️ Длительность: <b>{time_text}</b>\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"⏰ Мут будет автоматически снят через {time_text}."
        )
    else:
        notification_text = (
            f"🔇 <b>Вы были замьючены</b>\n\n"
            f"⏱️ Длительность: <b>бессрочно</b>\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"💡 Обратитесь к администратору для снятия мута."
        )
    await send_private_notification(context, target_id, notification_text, chat_title)


@error_handler("unmute")
async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение для снятия мута.\n\n"
            "💡 Примеры:\n"
            "• <code>/unmute @username</code>\n"
            "• Ответьте на сообщение и напишите <code>/unmute</code>"
        )
        return

    # Получаем информацию о пользователе
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    await _lift_restrictions(context, chat.id, target_id)

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_mute(target_id, chat.id)
    await db.log_action("unmute", target_id, update.effective_user.id)

    job_name = f"unmute:{chat.id}:{target_id}"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    await message.reply_html(
        f"🔊 <b>Мут снят</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"✅ Пользователь снова может писать"
    )
    
    # Отправляем уведомление в личку
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"🔊 <b>Мут снят</b>\n\n"
        f"✅ Вы снова можете писать в чате.",
        chat_title,
    )


@error_handler("banlist")
async def cmd_banlist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список забаненных пользователей (чёрный список)"""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return
    
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    rows = await db.list_blacklist()
    
    if not rows:
        await message.reply_html(
            "🚫 <b>Список забаненных</b>\n\n"
            "📭 Список пуст. Все пользователи могут входить в чат."
        )
        return
    
    # Формируем список пользователей
    lines = []
    for idx, (user_id, reason) in enumerate(rows, 1):
        try:
            # Пытаемся получить информацию о пользователе
            try:
                user_info = await context.bot.get_chat(user_id)
                username = user_info.username if hasattr(user_info, 'username') else None
                user_display = f"@{username}" if username else (user_info.first_name if hasattr(user_info, 'first_name') else f"ID {user_id}")
            except Exception:
                # Если не получилось через get_chat, пробуем через get_chat_member
                try:
                    target_user = await context.bot.get_chat_member(chat.id, user_id)
                    username = target_user.user.username
                    user_display = f"@{username}" if username else target_user.user.full_name
                except Exception:
                    user_display = f"ID {user_id}"
        except Exception:
            user_display = f"ID {user_id}"
        
        reason_text = reason if reason else "Причина не указана"
        lines.append(f"{idx}. {user_display} (<code>{user_id}</code>)\n   📝 <i>{reason_text}</i>")
    
    # Разбиваем на части, если список слишком длинный (Telegram лимит ~4096 символов)
    text_parts = []
    current_text = "🚫 <b>Список забаненных</b>\n\n"
    current_text += f"👥 Всего пользователей: <b>{len(rows)}</b>\n\n"
    
    for line in lines:
        if len(current_text + line + "\n\n") > 4000:
            text_parts.append(current_text)
            current_text = ""
        current_text += line + "\n\n"
    
    if current_text:
        text_parts.append(current_text)
    
    # Отправляем сообщения
    for i, text_part in enumerate(text_parts):
        if i == 0:
            await message.reply_html(text_part)
        else:
            await message.reply_html(text_part)


@error_handler("mutelist")
async def cmd_mutelist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список замьюченных пользователей в текущем чате"""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return
    
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return
    
    if chat.type == "private":
        await message.reply_html("❌ Эта команда работает только в группах!")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    mutes = await db.get_active_mutes_for_chat(chat.id)
    
    if not mutes:
        await safe_reply_html(
            message,
            "🔇 <b>Список замьюченных</b>\n\n"
            "📭 В этом чате нет замьюченных пользователей."
        )
        return
    
    # Фильтруем только активные муты (если until_timestamp есть, проверяем что он в будущем)
    now_ts = int(datetime.now(timezone.utc).timestamp())
    active_mutes = []
    
    for user_id, until_ts in mutes:
        if until_ts is None:
            # Бессрочный мут
            active_mutes.append((user_id, None))
        elif until_ts > now_ts:
            # Временный мут, который ещё активен
            active_mutes.append((user_id, until_ts))
        # Если until_ts <= now_ts, мут истёк, пропускаем
    
    if not active_mutes:
        await message.reply_html(
            "🔇 <b>Список замьюченных</b>\n\n"
            "📭 В этом чате нет активных мутов."
        )
        return
    
    # Формируем список пользователей
    lines = []
    for idx, (user_id, until_ts) in enumerate(active_mutes, 1):
        try:
            target_user = await context.bot.get_chat_member(chat.id, user_id)
            username = target_user.user.username
            user_display = f"@{username}" if username else target_user.user.full_name
        except Exception:
            user_display = f"ID {user_id}"
        
        if until_ts is None:
            duration_text = "♾️ Бессрочно"
        else:
            until_dt = datetime.fromtimestamp(until_ts, tz=timezone.utc)
            remaining = until_dt - datetime.now(timezone.utc)
            
            if remaining.total_seconds() <= 0:
                continue  # Мут истёк, пропускаем
            
            days = remaining.days
            hours, remainder = divmod(int(remaining.total_seconds()), 3600)
            minutes, _ = divmod(remainder, 60)
            
            if days > 0:
                duration_text = f"⏰ Осталось: {days} д. {hours} ч."
            elif hours > 0:
                duration_text = f"⏰ Осталось: {hours} ч. {minutes} мин."
            else:
                duration_text = f"⏰ Осталось: {minutes} мин."
        
        lines.append(f"{idx}. {user_display} (<code>{user_id}</code>)\n   {duration_text}")
    
    if not lines:
        await message.reply_html(
            "🔇 <b>Список замьюченных</b>\n\n"
            "📭 В этом чате нет активных мутов."
        )
        return
    
    # Разбиваем на части, если список слишком длинный
    text_parts = []
    current_text = "🔇 <b>Список замьюченных</b>\n\n"
    current_text += f"👥 Всего замьюченных: <b>{len(lines)}</b>\n\n"
    
    for line in lines:
        if len(current_text + line + "\n\n") > 4000:
            text_parts.append(current_text)
            current_text = ""
        current_text += line + "\n\n"
    
    if current_text:
        text_parts.append(current_text)
    
    # Отправляем сообщения
    for i, text_part in enumerate(text_parts):
        if i == 0:
            await message.reply_html(text_part)
        else:
            await message.reply_html(text_part)


@error_handler("blacklist")
async def cmd_blacklist(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return

    message = update.effective_message
    db: ModerationDatabase = context.application.bot_data["db"]

    if not context.args:
        entries = await db.get_audit_log(limit=10)
        if not entries:
            await message.reply_html(
                "📊 <b>Журнал действий</b>\n\n"
                "📭 Журнал пуст. Ещё не было выполнено действий модерации."
            )
            return
        
        formatted = "\n".join(
            f"• <code>{row['created_at']}</code> | <b>{row['action']}</b> → <code>{row['target_user_id']}</code>"
            + (f" ({row.get('metadata', '')})" if row.get('metadata') else "")
            for row in entries
        )
        await message.reply_html(
            "📊 <b>Журнал действий</b>\n\n"
            "📋 <i>Последние 10 записей:</i>\n\n" + formatted
        )
        return

    action = context.args[0].lower()

    if action not in {"add", "remove", "list"}:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование:\n"
            "• <code>/blacklist list</code> — показать список\n"
            "• <code>/blacklist add @username [причина]</code>\n"
            "• <code>/blacklist remove @username</code>\n\n"
            "💡 Также можно ответить на сообщение пользователя"
        )
        return

    if action == "list":
        rows = await db.list_blacklist()

        if not rows:
            await message.reply_html(
                "☠️ <b>Чёрный список</b>\n\n"
                "📭 Список пуст. Все пользователи могут входить в чат."
            )
            return

        lines = []
        for user_id, reason in rows:
            try:
                # Пытаемся получить информацию о пользователе
                target_user = await context.bot.get_chat_member(message.chat.id, user_id)
                username = target_user.user.username
                user_display = f"@{username}" if username else target_user.user.full_name
            except Exception:
                user_display = f"ID {user_id}"
            lines.append(f"• {user_display} (<code>{user_id}</code>) — <i>{reason}</i>")
        
        await message.reply_html(
            "☠️ <b>Чёрный список</b>\n\n"
            f"👥 Всего пользователей: <b>{len(rows)}</b>\n\n" + "\n".join(lines)
        )
        return

    # Для add и remove нужен пользователь
    target_id = await get_user_id_from_input(update, context, arg_index=1)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            f"• <code>/blacklist {action} @username</code>\n"
            f"• Ответьте на сообщение и напишите <code>/blacklist {action}</code>"
        )
        return

    try:
        target_user = await context.bot.get_chat_member(message.chat.id, target_id)
        user_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        user_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    if action == "add":
        reason = " ".join(context.args[2:]) if len(context.args) > 2 else "Добавлен вручную."
        await db.add_to_blacklist(target_id, reason)
        await db.log_action("blacklist_add", target_id, update.effective_user.id, reason)
        await message.reply_html(
            f"☠️ <b>Пользователь добавлен в ЧС</b>\n\n"
            f"👤 <b>{user_name}</b>\n"
            f"🆔 {username_text}\n"
            f"📝 Причина: <i>{reason}</i>\n\n"
            f"🛑 При попытке вернуться будет автоматически забанен"
        )
        return

    await db.remove_from_blacklist(target_id)
    await db.log_action("blacklist_remove", target_id, update.effective_user.id)
    await message.reply_html(
        f"♻️ <b>Пользователь удалён из ЧС</b>\n\n"
        f"👤 <b>{user_name}</b>\n"
        f"🆔 {username_text}\n"
        f"✅ Теперь может входить в чат"
    )


@error_handler("setlevel")
async def cmd_setlevel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Устанавливает уровень администратора для пользователя."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    if len(context.args) < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/setlevel @username &lt;уровень&gt;</code>\n\n"
            "📊 <b>Уровни:</b>\n"
            "• <code>0</code> — 👤 Пользователь\n"
            "• <code>1</code> — 🛡️ Модератор (может мутить)\n"
            "• <code>2</code> — ⭐ Старший модератор (может банить, мутить)\n"
            "• <code>3</code> — 👑 Администратор (все права)\n"
            "• <code>4</code> — 🌟 Суперпользователь (нельзя понизить)\n\n"
            "💡 Примеры:\n"
            "• <code>/setlevel @username 2</code>\n"
            "• Ответьте на сообщение и напишите <code>/setlevel 2</code>"
        )
        return

    # Получаем user_id из @username или ответа
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username пользователя или ответьте на его сообщение.\n\n"
            "💡 Примеры:\n"
            "• <code>/setlevel @username 2</code>\n"
            "• Ответьте на сообщение и напишите <code>/setlevel 2</code>"
        )
        return

    # Уровень - это первый аргумент, если был ответ, иначе второй
    level_arg_index = 0 if message.reply_to_message else 1
    
    if len(context.args) <= level_arg_index:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📊 Укажите уровень (0-3)."
        )
        return

    try:
        new_level = int(context.args[level_arg_index])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Уровень должен быть числом."
        )
        return

    if new_level < 0 or new_level > ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            f"📊 Уровень должен быть от 0 до {ADMIN_LEVEL_SUPERUSER}."
        )
        return

    # Проверяем, что нельзя понизить суперпользователя
    target_level = await get_user_level(target_id, chat.id, context)
    if target_level == ADMIN_LEVEL_SUPERUSER and new_level < ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🌟 Нельзя понизить уровень суперпользователя."
        )
        return

    # Проверяем, что нельзя повысить до суперпользователя (только через конфиг)
    if new_level == ADMIN_LEVEL_SUPERUSER:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🌟 Уровень суперпользователя можно установить только через конфигурацию бота."
        )
        return

    # Проверяем, что нельзя изменить уровень пользователя с более высоким уровнем
    moderator_level = await get_user_level(update.effective_user.id, chat.id, context)
    if target_level >= moderator_level and target_id != update.effective_user.id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔒 Вы не можете изменить уровень пользователя с равным или более высоким уровнем."
        )
        return

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.set_admin_level(target_id, chat.id, new_level)
    await db.log_action(
        "set_level",
        target_id,
        update.effective_user.id,
        f"Установлен уровень {new_level}",
    )

    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    await message.reply_html(
        f"✅ <b>Уровень установлен</b>\n\n"
        f"👤 Пользователь: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📊 Новый уровень: {LEVEL_NAMES.get(new_level, f'Уровень {new_level}')}\n"
        f"📈 Было: {LEVEL_NAMES.get(target_level, f'Уровень {target_level}')}"
    )


@error_handler("level")
async def cmd_level(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает уровень пользователя."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    # Получаем user_id из @username, ответа или используем свой
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    
    if not target_id:
        # Если не указан, показываем свой уровень
        target_id = update.effective_user.id

    user_level = await get_user_level(target_id, chat.id, context)

    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None

    username_text = f"@{username}" if username else f"<code>{target_id}</code>"

    await message.reply_html(
        f"📊 <b>Уровень пользователя</b>\n\n"
        f"👤 <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"📈 Уровень: {LEVEL_NAMES.get(user_level, f'Уровень {user_level}')}"
    )


@error_handler("levels")
async def cmd_levels(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех администраторов с уровнями."""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_MODERATOR):
        return

    message = update.effective_message
    chat = update.effective_chat

    if not message or not chat:
        return

    db: ModerationDatabase = context.application.bot_data["db"]
    admins = await db.get_all_admins(chat.id)

    if not admins:
        await message.reply_html(
            "📊 <b>Список администраторов</b>\n\n"
            "📭 Нет пользователей с установленными уровнями.\n\n"
            "💡 Используйте <code>/setlevel</code> для назначения уровней."
        )
        return

    lines = []
    for user_id, level in admins:
        try:
            target_user = await context.bot.get_chat_member(chat.id, user_id)
            user_name = target_user.user.full_name
        except Exception:
            user_name = f"ID {user_id}"

        level_name = LEVEL_NAMES.get(level, f"Уровень {level}")
        lines.append(f"• {level_name} — <b>{user_name}</b> (<code>{user_id}</code>)")

    await message.reply_html(
        "📊 <b>Список администраторов</b>\n\n"
        f"👥 Всего: <b>{len(admins)}</b>\n\n" + "\n".join(lines)
    )


# ========== ЭКОНОМИКА ==========

# Работы для заработка
JOBS = [
    {"name": "👨‍💼 Офисный работник", "min": 50, "max": 150, "emoji": "💼"},
    {"name": "👷 Строитель", "min": 80, "max": 200, "emoji": "🏗️"},
    {"name": "👨‍🍳 Повар", "min": 60, "max": 180, "emoji": "🍳"},
    {"name": "🚕 Таксист", "min": 70, "max": 190, "emoji": "🚖"},
    {"name": "👨‍💻 Программист", "min": 100, "max": 300, "emoji": "💻"},
    {"name": "👨‍⚕️ Врач", "min": 120, "max": 280, "emoji": "⚕️"},
    {"name": "👨‍🎨 Художник", "min": 90, "max": 250, "emoji": "🎨"},
    {"name": "👨‍🔬 Учёный", "min": 150, "max": 400, "emoji": "🔬"},
]

WORK_COOLDOWN = 300  # 5 минут в секундах


@error_handler("balance")
async def cmd_balance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает баланс пользователя."""
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    # Используем force_refresh для получения актуального баланса из БД
    balance = await economy_db.get_balance(user_id, force_refresh=True)
    
    keyboard = [
        [
            InlineKeyboardButton("💼 Работать", callback_data="quick_work"),
            InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
        ],
        [
            InlineKeyboardButton("📊 Топ игроков", callback_data="quick_top"),
            InlineKeyboardButton("💸 Перевести", callback_data="quick_pay_info"),
        ],
        [
            InlineKeyboardButton("🔄 Обновить", callback_data="quick_balance"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_html(
        f"💰 <b>Ваш баланс</b>\n\n"
        f"💵 <b>{balance:,}</b> монет\n\n"
        f"💡 <b>Быстрые действия:</b>",
        reply_markup=reply_markup
    )


@error_handler("work")
async def cmd_work(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Работа для заработка денег."""
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    now = int(datetime.now(timezone.utc).timestamp())
    last_work = await economy_db.get_last_work_time(user_id)
    
    if last_work and (now - last_work) < WORK_COOLDOWN:
        remaining = WORK_COOLDOWN - (now - last_work)
        minutes = remaining // 60
        seconds = remaining % 60
        
        keyboard = [
            [
                InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
                InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
            ],
            [
                InlineKeyboardButton("🔄 Обновить", callback_data="quick_work"),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_html(
            f"⏰ <b>Работать можно только раз в 5 минут!</b>\n\n"
            f"⏳ Осталось: <b>{minutes} мин. {seconds} сек.</b>",
            reply_markup=reply_markup
        )
        return
    
    # Выбираем случайную работу
    job = random.choice(JOBS)
    earnings = random.randint(job["min"], job["max"])
    
    new_balance = await economy_db.add_balance(
        user_id, earnings, "work", f"Работа: {job['name']}"
    )
    await economy_db.set_last_work_time(user_id, now)
    
    keyboard = [
        [
            InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
            InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
        ],
        [
            InlineKeyboardButton("📊 Топ игроков", callback_data="quick_top"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_html(
        f"{job['emoji']} <b>Работа выполнена!</b>\n\n"
        f"💼 Работа: <b>{job['name']}</b>\n"
        f"💰 Заработано: <b>+{earnings:,}</b> монет\n"
        f"💵 Новый баланс: <b>{new_balance:,}</b> монет\n\n"
        f"⏰ Следующая работа через 5 минут",
        reply_markup=reply_markup
    )


@error_handler("casino")
async def cmd_casino(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Казино с различными играми."""
    message = update.effective_message
    
    if not context.args:
        keyboard = [
            [
                InlineKeyboardButton("🪙 Монетка (x2)", callback_data="casino_game_coin"),
                InlineKeyboardButton("🎲 Кубик (x6)", callback_data="casino_game_dice"),
            ],
            [
                InlineKeyboardButton("🎰 Слот (x10)", callback_data="casino_game_slot"),
                InlineKeyboardButton("🎡 Рулетка (x36)", callback_data="casino_game_roulette"),
            ],
            [
                InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await message.reply_html(
            "🎰 <b>Казино</b>\n\n"
            "🎲 <b>Доступные игры:</b>\n"
            "🪙 <b>Монетка</b> — подбросить монетку (x2)\n"
            "🎲 <b>Кубик</b> — бросить кубик (x6)\n"
            "🎰 <b>Слот-машина</b> — слот-машина (x10)\n"
            "🎡 <b>Рулетка</b> — рулетка (x36)\n\n"
            "💡 Минимальная ставка: <b>10</b> монет\n\n"
            "🎯 <b>Выберите игру:</b>",
            reply_markup=reply_markup
        )
        return
    
    game = context.args[0].lower()
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите ставку.\n\n"
            "💡 Пример: <code>/casino coin 100</code>"
        )
        return
    
    try:
        bet = int(context.args[1])
    except ValueError:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Ставка должна быть числом."
        )
        return
    
    if bet < 10:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная ставка: <b>10</b> монет"
        )
        return
    
    balance = await economy_db.get_balance(user_id)
    if balance < bet:
        await message.reply_html(
            "❌ <b>Недостаточно средств</b>\n\n"
            f"💰 Ваш баланс: <b>{balance:,}</b> монет\n"
            f"💵 Ставка: <b>{bet:,}</b> монет"
        )
        return
    
    # Списываем ставку
    success, new_balance = await economy_db.subtract_balance(
        user_id, bet, "casino_bet", f"Ставка в {game}"
    )
    
    if not success:
        await message.reply_html("❌ <b>Ошибка при списании средств</b>")
        return
    
    if game == "coin":
        # Подбросить монетку: 50% шанс выиграть x2
        win = random.choice([True, False])
        if win:
            prize = bet * 2
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: монетка"
            )
            await message.reply_html(
                f"🪙 <b>Монетка подброшена!</b>\n\n"
                f"🎯 Результат: <b>Орёл</b> 🦅\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🪙 <b>Монетка подброшена!</b>\n\n"
                f"🎯 Результат: <b>Решка</b> 🪙\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "dice":
        # Бросить кубик: нужно выбросить 6 для выигрыша x6
        roll = random.randint(1, 6)
        if roll == 6:
            prize = bet * 6
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: кубик"
            )
            await message.reply_html(
                f"🎲 <b>Кубик брошен!</b>\n\n"
                f"🎯 Результат: <b>{roll}</b> 🎲\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 5:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎲 <b>Кубик брошен!</b>\n\n"
                f"🎯 Результат: <b>{roll}</b> 🎲\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💡 Нужно было выбросить 6!\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "slot":
        # Слот-машина: нужно 3 одинаковых символа для выигрыша x10
        symbols = ["🍒", "🍋", "🍊", "🍇", "🔔", "⭐"]
        result = [random.choice(symbols) for _ in range(3)]
        
        if result[0] == result[1] == result[2]:
            prize = bet * 10
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", "Выигрыш: слот"
            )
            await message.reply_html(
                f"🎰 <b>Слот-машина!</b>\n\n"
                f"🎯 Результат: {' '.join(result)}\n"
                f"🎉 <b>ДЖЕКПОТ!</b>\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 9:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎰 <b>Слот-машина!</b>\n\n"
                f"🎯 Результат: {' '.join(result)}\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    elif game == "roulette":
        if len(context.args) < 3:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "📝 Укажите число от 0 до 36.\n\n"
                "💡 Пример: <code>/casino roulette 100 7</code>"
            )
            return
        
        try:
            chosen = int(context.args[2])
        except ValueError:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "🔢 Число должно быть от 0 до 36."
            )
            return
        
        if chosen < 0 or chosen > 36:
            await message.reply_html(
                "❌ <b>Ошибка</b>\n\n"
                "🔢 Число должно быть от 0 до 36."
            )
            return
        
        # Рулетка: выигрыш x36 если угадали число
        result = random.randint(0, 36)
        if chosen == result:
            prize = bet * 36
            final_balance = await economy_db.add_balance(
                user_id, prize, "casino_win", f"Выигрыш: рулетка ({result})"
            )
            await message.reply_html(
                f"🎡 <b>Рулетка!</b>\n\n"
                f"🎯 Выпало: <b>{result}</b>\n"
                f"🎯 Ваша ставка: <b>{chosen}</b>\n"
                f"🎉 <b>ВЫИГРЫШ!</b>\n"
                f"💰 Выигрыш: <b>+{prize:,}</b> монет\n"
                f"💵 Чистая прибыль: <b>+{bet * 35:,}</b> монет\n"
                f"💎 Баланс: <b>{final_balance:,}</b> монет"
            )
        else:
            await message.reply_html(
                f"🎡 <b>Рулетка!</b>\n\n"
                f"🎯 Выпало: <b>{result}</b>\n"
                f"🎯 Ваша ставка: <b>{chosen}</b>\n"
                f"💸 Проигрыш: <b>-{bet:,}</b> монет\n"
                f"💎 Баланс: <b>{new_balance:,}</b> монет"
            )
    
    else:
        await message.reply_html(
            "❌ <b>Неизвестная игра</b>\n\n"
            "🎲 Доступные игры: coin, dice, slot, roulette"
        )


@error_handler("pay")
async def cmd_pay(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Перевести деньги другому пользователю."""
    message = update.effective_message
    chat = update.effective_chat
    
    if not message or not chat:
        return
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/pay @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/pay @username 1000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    if target_id == update.effective_user.id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🚫 Нельзя переводить деньги самому себе!"
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для перевода."
        )
        return
    
    if amount < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная сумма перевода: <b>1</b> монета"
        )
        return
    
    user_id = update.effective_user.id
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    
    balance = await economy_db.get_balance(user_id)
    if balance < amount:
        await message.reply_html(
            "❌ <b>Недостаточно средств</b>\n\n"
            f"💰 Ваш баланс: <b>{balance:,}</b> монет"
        )
        return
    
    # Переводим деньги
    success, sender_balance = await economy_db.subtract_balance(
        user_id, amount, "transfer_out", f"Перевод пользователю {target_id}", target_id
    )
    if not success:
        await message.reply_html("❌ <b>Ошибка при переводе</b>")
        return
    
    receiver_balance = await economy_db.add_balance(
        target_id, amount, "transfer_in", f"Перевод от пользователя {user_id}", user_id
    )
    
    try:
        target_user = await context.bot.get_chat_member(chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Перевод выполнен</b>\n\n"
        f"👤 Получатель: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш баланс: <b>{sender_balance:,}</b> монет"
    )
    
    # Отправляем уведомление получателю в личку
    try:
        sender_user = await context.bot.get_chat_member(chat.id, user_id)
        sender_name = sender_user.user.full_name
        sender_username = sender_user.user.username
    except Exception:
        sender_name = f"ID {user_id}"
        sender_username = None
    
    sender_display = f"@{sender_username}" if sender_username else sender_name
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Вам переведены деньги</b>\n\n"
        f"👤 Отправитель: <b>{sender_display}</b>\n"
        f"💵 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш новый баланс: <b>{receiver_balance:,}</b> монет",
        chat_title,
    )


@error_handler("top")
async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает топ пользователей по балансу."""
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    top_users = await economy_db.get_top_balance(limit=10)
    
    keyboard = [
        [
            InlineKeyboardButton("💰 Мой баланс", callback_data="quick_balance"),
            InlineKeyboardButton("🔄 Обновить", callback_data="quick_top"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if not top_users:
        await update.message.reply_html(
            "📊 <b>Топ богачей</b>\n\n"
            "📭 Пока никого нет в рейтинге.",
            reply_markup=reply_markup
        )
        return
    
    lines = []
    chat = update.effective_chat
    medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
    
    for idx, (user_id, balance) in enumerate(top_users):
        try:
            target_user = await context.bot.get_chat_member(chat.id, user_id)
            user_name = target_user.user.full_name
            username = target_user.user.username
        except Exception:
            user_name = f"ID {user_id}"
            username = None
        
        medal = medals[idx] if idx < len(medals) else f"{idx + 1}."
        username_display = f"@{username}" if username else user_name
        lines.append(f"{medal} <b>{username_display}</b> — <b>{balance:,}</b> 💰")
    
    await update.message.reply_html(
        "📊 <b>Топ богачей</b>\n\n" + "\n".join(lines),
        reply_markup=reply_markup
    )


# ========== АДМИНСКИЕ КОМАНДЫ ЭКОНОМИКИ ==========

@error_handler("give")
async def cmd_give(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выдать валюту пользователю (только для админов уровня 3+)."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_ADMIN):
        return
    
    message = update.effective_message
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/give @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/give @username 1000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для выдачи."
        )
        return
    
    if amount < 1:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Минимальная сумма: <b>1</b> монета"
        )
        return
    
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    admin_id = update.effective_user.id
    
    new_balance = await economy_db.add_balance(
        target_id,
        amount,
        "admin_give",
        f"Выдано администратором {admin_id}",
    )
    
    # Логируем действие
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.log_action(
        "give_currency",
        target_id,
        admin_id,
        f"Выдано {amount} монет через /give",
    )
    
    try:
        target_user = await context.bot.get_chat_member(update.effective_chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Валюта выдана</b>\n\n"
        f"👤 Получатель: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Новый баланс: <b>{new_balance:,}</b> монет"
    )
    
    # Отправляем уведомление в личку
    chat = update.effective_chat
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Вам выдана валюта</b>\n\n"
        f"💵 Сумма: <b>{amount:,}</b> монет\n"
        f"💎 Ваш новый баланс: <b>{new_balance:,}</b> монет\n\n"
        f"👤 Выдано администратором",
        chat_title,
    )


@error_handler("setbalance")
async def cmd_setbalance(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Установить баланс пользователя (только для суперпользователей)."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_SUPERUSER):
        return
    
    message = update.effective_message
    
    if len(context.args) < 2:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Использование: <code>/setbalance @username &lt;сумма&gt;</code>\n\n"
            "💡 Пример: <code>/setbalance @username 5000</code>"
        )
        return
    
    # Получаем получателя
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "📝 Укажите @username получателя или ответьте на его сообщение."
        )
        return
    
    try:
        amount = int(context.args[1] if not message.reply_to_message else context.args[0])
    except (ValueError, IndexError):
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "🔢 Укажите сумму для установки."
        )
        return
    
    if amount < 0:
        await message.reply_html(
            "❌ <b>Ошибка</b>\n\n"
            "💰 Баланс не может быть отрицательным."
        )
        return
    
    economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
    admin_id = update.effective_user.id
    
    await economy_db.set_balance(
        target_id,
        amount,
        "admin_set",
        f"Баланс установлен администратором {admin_id}",
    )
    
    # Логируем действие
    db: ModerationDatabase = context.application.bot_data["db"]
    await db.log_action(
        "set_balance",
        target_id,
        admin_id,
        f"Баланс установлен на {amount} через /setbalance",
    )
    
    try:
        target_user = await context.bot.get_chat_member(update.effective_chat.id, target_id)
        target_name = target_user.user.full_name
        username = target_user.user.username
    except Exception:
        target_name = f"ID {target_id}"
        username = None
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    await message.reply_html(
        f"✅ <b>Баланс установлен</b>\n\n"
        f"👤 Пользователь: <b>{target_name}</b>\n"
        f"🆔 {username_text}\n"
        f"💰 Новый баланс: <b>{amount:,}</b> монет"
    )
    
    # Отправляем уведомление в личку
    chat = update.effective_chat
    chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
    await send_private_notification(
        context,
        target_id,
        f"💰 <b>Ваш баланс был изменён</b>\n\n"
        f"💎 Новый баланс: <b>{amount:,}</b> монет\n\n"
        f"👤 Изменено администратором",
        chat_title,
    )


@error_handler("logger")
async def cmd_logger(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Скрытая команда для просмотра всех изменений в базе данных. Только для суперпользователей."""
    if not await ensure_privileged(update, context, ADMIN_LEVEL_SUPERUSER):
        return
    
    message = update.effective_message
    db: ModerationDatabase = context.application.bot_data["db"]
    
    # Получаем параметры (тип логов и лимит)
    log_type = "all"
    limit = 20
    
    if context.args:
        # Первый аргумент - тип логов
        log_type = context.args[0].lower()
        
        # Второй аргумент - лимит (если есть и это число)
        if len(context.args) > 1:
            try:
                limit = int(context.args[1])
            except ValueError:
                pass  # Если не число, используем дефолтный лимит
    
    if limit > 100:
        limit = 100  # Максимальный лимит
    if limit < 1:
        limit = 1  # Минимальный лимит
    
    result_text = f"📊 <b>Логи базы данных</b>\n\n"
    
    if log_type in ["all", "audit", "actions"]:
        # Логи действий модерации
        audit_logs = await db.get_audit_log(limit)
        result_text += f"🔍 <b>Логи действий модерации</b> (последние {len(audit_logs)}):\n\n"
        
        if audit_logs:
            for log in audit_logs[:10]:  # Показываем первые 10
                action = log.get("action", "unknown")
                target_id = log.get("target_user_id", 0)
                moderator_id = log.get("moderator_id", 0)
                metadata = log.get("metadata", "")
                created_at = log.get("created_at", "")
                
                # Формируем текст для цитаты
                quote_text = (
                    f"🔧 <b>Действие:</b> {action}\n"
                    f"👤 <b>Цель:</b> <code>{target_id}</code>\n"
                    f"🛡️ <b>Модератор:</b> <code>{moderator_id}</code>\n"
                    f"🕐 <b>Время:</b> {created_at}"
                )
                if metadata:
                    quote_text += f"\n📝 <b>Доп. инфо:</b> {metadata[:50]}"
                
                result_text += f"<blockquote>{quote_text}</blockquote>\n\n"
        else:
            result_text += "Нет записей\n\n"
    
    if log_type in ["all", "errors"]:
        # Логи ошибок
        error_logs = await db.get_error_logs(limit)
        result_text += f"❌ <b>Логи ошибок</b> (последние {len(error_logs)}):\n\n"
        
        if error_logs:
            for log in error_logs[:10]:  # Показываем первые 10
                error_id = log.get("id", 0)
                error_type = log.get("error_type", "Unknown")
                error_message = log.get("error_message", "")[:100]
                command = log.get("command", "N/A")
                user_id = log.get("user_id", 0)
                created_at = log.get("created_at", "")
                
                # Формируем текст для цитаты
                quote_text = (
                    f"🔴 <b>#{error_id}</b> {error_type}\n"
                    f"📝 <b>Сообщение:</b> {error_message}\n"
                    f"🔧 <b>Команда:</b> {command}\n"
                )
                if user_id:
                    quote_text += f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                quote_text += f"🕐 <b>Время:</b> {created_at}"
                
                result_text += f"<blockquote>{quote_text}</blockquote>\n\n"
        else:
            result_text += "Нет записей\n\n"
    
    result_text += (
        f"\n💡 <b>Использование:</b>\n"
        f"<code>/logger</code> - все логи\n"
        f"<code>/logger audit</code> - только действия модерации\n"
        f"<code>/logger errors</code> - только ошибки\n"
        f"<code>/logger all 50</code> - все логи (50 записей)"
    )
    
    await message.reply_html(result_text)


# Предзагруженные тексты для help меню (для ускорения)
HELP_TEXTS = {
    "help_main": {
        "text": (
            "👋 <b>Добро пожаловать в мои команды!</b>\n\n"
            "🛡️ Я <b>Страж Чата</b> — ваш помощник в модерации и развлечениях.\n\n"
            "📌 <b>Доступные разделы:</b>\n"
            "🔨 Модерация — управление пользователями\n"
            "💰 Экономика — заработок и казино\n"
            "🎮 Игры — Мафия и развлечения\n"
            "🛠️ Утилиты — полезные инструменты\n"
            "🎫 Тикеты — система поддержки\n"
            "📋 Чёрный список — управление ЧС\n"
            "👥 Уровни админов — система прав\n\n"
            "📌 Выберите раздел, чтобы узнать больше:"
        ),
        "keyboard": [
            [
                InlineKeyboardButton("🔨 Модерация", callback_data="help_moderation"),
                InlineKeyboardButton("💰 Экономика", callback_data="help_economy"),
            ],
            [
                InlineKeyboardButton("🎮 Игры", callback_data="help_games"),
                InlineKeyboardButton("🛠️ Утилиты", callback_data="help_utils"),
            ],
            [
                InlineKeyboardButton("🎫 Тикеты", callback_data="help_tickets"),
                InlineKeyboardButton("📋 Чёрный список", callback_data="help_blacklist"),
            ],
            [
                InlineKeyboardButton("👥 Уровни админов", callback_data="help_levels"),
            ],
        ],
    },
    "help_moderation": {
        "text": (
            "🔨 <b>Модерация</b>\n\n"
            "🚫 <code>/ban [причина]</code>\n"
            "Бан по ответу, добавление в ЧС\n"
            "📊 Требуется: ⭐ Старший модератор\n\n"
            "✅ <code>/unban @username</code>\n"
            "Снять бан и удалить из ЧС\n"
            "📊 Требуется: ⭐ Старший модератор\n\n"
            "🔇 <code>/mute &lt;минуты&gt; [причина]</code>\n"
            "Мут по ответу или @username\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "🔊 <code>/unmute</code>\n"
            "Снять мут по ответу или @username\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "🔗 <code>/antilink</code>\n"
            "Управление удалением ссылок и пересылок\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "📋 <code>/banlist</code>\n"
            "Показать список забаненных пользователей\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "📋 <code>/mutelist</code>\n"
            "Показать список замьюченных в чате\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "💡 Все команды работают с @username или по ответу на сообщение"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_economy": {
        "text": (
            "💰 <b>Экономика</b>\n\n"
            "💵 <code>/balance</code>\n"
            "Показать ваш баланс\n\n"
            "💼 <code>/work</code>\n"
            "Работать для заработка денег\n"
            "⏰ Кулдаун: 5 минут\n\n"
            "🎰 <code>/casino</code>\n"
            "Казино с различными играми:\n"
            "• <code>/casino coin &lt;ставка&gt;</code> — монетка (x2)\n"
            "• <code>/casino dice &lt;ставка&gt;</code> — кубик (x6)\n"
            "• <code>/casino slot &lt;ставка&gt;</code> — слот (x10)\n"
            "• <code>/casino roulette &lt;ставка&gt; &lt;0-36&gt;</code> — рулетка (x36)\n\n"
            "💸 <code>/pay @username &lt;сумма&gt;</code>\n"
            "Перевести деньги другому пользователю\n\n"
            "📊 <code>/top</code>\n"
            "Топ-10 богачей\n\n"
            "💡 Минимальная ставка в казино: 10 монет"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_blacklist": {
        "text": (
            "📋 <b>Чёрный список</b>\n\n"
            "📜 <code>/blacklist</code>\n"
            "Журнал действий (последние 10)\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "📋 <code>/blacklist list</code>\n"
            "Показать чёрный список\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "➕ <code>/blacklist add @username [причина]</code>\n"
            "Добавить пользователя в ЧС\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "➖ <code>/blacklist remove @username</code>\n"
            "Удалить пользователя из ЧС\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "💡 Пользователи из ЧС автоматически банится при попытке вернуться"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_levels": {
        "text": (
            "👥 <b>Уровни администраторов</b>\n\n"
            "📊 <b>Система уровней:</b>\n"
            "• <code>0</code> — 👤 Пользователь\n"
            "• <code>1</code> — 🛡️ Модератор (может мутить)\n"
            "• <code>2</code> — ⭐ Старший модератор (может банить, мутить)\n"
            "• <code>3</code> — 👑 Администратор (все права)\n"
            "• <code>4</code> — 🌟 Суперпользователь\n\n"
            "📊 <code>/level [@username]</code>\n"
            "Показать уровень пользователя\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "📋 <code>/levels</code>\n"
            "Список всех администраторов с уровнями\n"
            "📊 Требуется: 🛡️ Модератор\n\n"
            "⚙️ <code>/setlevel @username &lt;уровень&gt;</code>\n"
            "Установить уровень пользователю\n"
            "📊 Требуется: 👑 Администратор\n\n"
            "💡 Уровни можно повышать и понижать"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_tickets": {
        "text": (
            "🎫 <b>Тикеты поддержки</b>\n\n"
            "📝 <b>Для пользователей:</b>\n\n"
            "🎫 <code>/ticket [тема] [сообщение]</code>\n"
            "Создать новый тикет поддержки\n"
            "💡 <b>Пример:</b> <code>/ticket Проблема с ботом Не работает команда /work</code>\n\n"
            "📋 <code>/mytickets</code>\n"
            "Показать все ваши тикеты и их статусы\n\n"
            "💬 <code>/ticketreply [номер] [сообщение]</code>\n"
            "Добавить ответ в тикет\n"
            "💡 <b>Пример:</b> <code>/ticketreply 1 Уточняю детали проблемы</code>\n\n"
            "━━━━━━━━━━━━━━━━━━━━\n\n"
            "🔧 <b>Для администраторов:</b>\n\n"
            "📊 <code>/tickets</code>\n"
            "Показать все тикеты системы\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "🔒 <code>/ticketclose [номер]</code>\n"
            "Закрыть тикет\n"
            "💡 <b>Пример:</b> <code>/ticketclose 5</code>\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "👤 <code>/ticketassign [номер] [admin_id]</code>\n"
            "Назначить тикет администратору\n"
            "💡 <b>Пример:</b> <code>/ticketassign 5 123456789</code>\n"
            "📊 Требуется: 🌟 Суперпользователь\n\n"
            "💡 <b>Тикеты</b> позволяют обращаться за помощью к администраторам. Все тикеты приватны и видны только вам и администраторам."
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_games": {
        "text": (
            "🎮 <b>Игры и развлечения</b>\n\n"
            "🎭 <code>/mafia</code>\n"
            "Игра Мафия — классическая игра с ролями\n"
            "💡 Команды:\n"
            "• <code>/mafia create</code> — создать игру\n"
            "• <code>/mafia join</code> — присоединиться\n"
            "• <code>/mafia start</code> — начать игру (минимум 4 игрока)\n"
            "• <code>/mafia leave</code> — покинуть игру\n"
            "• <code>/mafia status</code> — статус игры\n\n"
            "🎲 <code>/quiz</code>\n"
            "Викторина с вопросами\n\n"
            "🪙 <code>/coin</code>\n"
            "Подбросить монетку (орёл/решка)\n\n"
            "🎲 <code>/dice [грани]</code>\n"
            "Бросить кубик\n"
            "💡 Пример: <code>/dice 20</code>\n\n"
            "🎲 <code>/random [min] [max]</code>\n"
            "Случайное число в диапазоне\n"
            "💡 Пример: <code>/random 1 100</code>"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
    "help_utils": {
        "text": (
            "🛠️ <b>Полезные утилиты</b>\n\n"
            "👤 <code>/profile [@username]</code>\n"
            "Профиль пользователя с статистикой\n"
            "💡 Показывает активность, наказания, баланс\n"
            "💡 Без аргументов — ваш профиль\n\n"
            "🌤️ <code>/weather [город]</code>\n"
            "Погода для города\n"
            "💡 Пример: <code>/weather Москва</code>\n\n"
            "💱 <code>/convert [сумма] [из] [в]</code>\n"
            "Конвертер валют\n"
            "💡 Пример: <code>/convert 100 USD RUB</code>\n"
            "📊 Валюты: USD, EUR, RUB, GBP, JPY, CNY, KZT, UAH\n\n"
            "🔐 <code>/password [длина] [символы]</code>\n"
            "Генератор паролей\n"
            "💡 Пример: <code>/password 16</code>\n\n"
            "💡 <code>/advice</code>\n"
            "Случайный совет\n\n"
            "📚 <code>/fact</code>\n"
            "Случайный интересный факт"
        ),
        "keyboard": [[InlineKeyboardButton("◀️ Назад", callback_data="help_main")]],
    },
}


@error_handler("help")
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает главное меню с кнопками (оптимизировано)."""
    # Используем предзагруженные данные для ускорения
    help_data = HELP_TEXTS.get("help_main")
    if not help_data:
        logger.error("help_main not found in HELP_TEXTS!")
        await safe_reply_html(update.message, "❌ Ошибка: меню помощи недоступно")
        return
    
    reply_markup = InlineKeyboardMarkup(help_data["keyboard"])
    
    await safe_reply_html(
        update.message,
        help_data["text"],
        reply_markup=reply_markup,
    )


@rate_limit()
@filter_old_messages
async def help_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик нажатий на кнопки меню помощи (оптимизирован для быстрой реакции)."""
    query = update.callback_query
    if not query:
        return
    
    # Отвечаем на callback СРАЗУ для мгновенной реакции пользователя
    await query.answer()
    
    # Получаем данные из предзагруженного словаря (быстро, без задержек)
    help_data = HELP_TEXTS.get(query.data)
    if not help_data:
        logger.warning(f"Help data not found for callback: {query.data}")
        return
    
    try:
        # Создаём клавиатуру
        reply_markup = InlineKeyboardMarkup(help_data["keyboard"])
        
        # Редактируем сообщение
        await query.edit_message_text(
            help_data["text"],
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML,
        )
    except Exception as e:
        logger.error(f"Ошибка при обработке help callback {query.data}: {e}", exc_info=True)
        # Пытаемся отправить новое сообщение, если редактирование не удалось
        try:
            await query.message.reply_html(
                help_data["text"],
                reply_markup=InlineKeyboardMarkup(help_data["keyboard"]),
            )
        except Exception:
            pass


async def unmute_job(context: CallbackContext) -> None:
    data = context.job.data or {}
    chat_id = data.get("chat_id")
    user_id = data.get("user_id")

    if not chat_id or not user_id:
        return

    await _lift_restrictions(context, chat_id, user_id)

    db: ModerationDatabase = context.application.bot_data["db"]
    await db.remove_mute(user_id, chat_id)
    await db.log_action("auto_unmute", user_id, moderator_id=0)
    
    # Отправляем уведомление в личку о автоматическом снятии мута
    try:
        chat = await context.bot.get_chat(chat_id)
        chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
        await send_private_notification(
            context,
            user_id,
            f"🔊 <b>Мут автоматически снят</b>\n\n"
            f"✅ Время мута истекло. Вы снова можете писать в чате.",
            chat_title,
        )
    except Exception as e:
        logger.debug(f"Не удалось отправить уведомление о автоматическом снятии мута пользователю {user_id}: {e}")


async def _lift_restrictions(context: CallbackContext, chat_id: int, user_id: int) -> None:
    await context.bot.restrict_chat_member(
        chat_id,
        user_id,
        permissions=_build_default_permissions(),
    )


async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Приветствует новых участников группы."""
    if not update.message or not update.message.new_chat_members:
        return

    chat = update.effective_chat
    if not chat:
        return

    db: ModerationDatabase = context.application.bot_data["db"]

    for new_member in update.message.new_chat_members:
        # Пропускаем ботов
        if new_member.is_bot:
            continue

        user_id = new_member.id

        # Инициализируем статистику пользователя
        await db.init_user_stats(user_id, chat.id)

        # Проверяем чёрный список
        if await db.is_blacklisted(user_id):
            await context.bot.ban_chat_member(chat.id, user_id)
            await db.log_action("auto_ban_rejoin", user_id, moderator_id=0)
            try:
                await context.bot.send_message(
                    chat.id,
                    f"🛑 <b>Автоматический бан</b>\n\n"
                    f"👤 Пользователь <code>{user_id}</code> попытался войти в чат,\n"
                    f"но числится в чёрном списке.\n\n"
                    f"🚫 Бан применён автоматически",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
            continue

        # Приветствуем нового участника
        welcome_messages = [
            f"👋 <b>Добро пожаловать, {new_member.full_name}!</b>\n\n"
            f"🎉 Рады видеть тебя в нашем чате!\n"
            f"📖 Ознакомься с правилами и приятного общения!",
            
            f"🌟 <b>Новый участник!</b>\n\n"
            f"👋 Привет, <b>{new_member.full_name}</b>!\n"
            f"💬 Добро пожаловать в наш дружный чат!",
            
            f"🎊 <b>Приветствуем нового участника!</b>\n\n"
            f"👤 <b>{new_member.full_name}</b>\n"
            f"✨ Рады видеть тебя здесь!",
        ]

        welcome_text = random.choice(welcome_messages)

        try:
            await context.bot.send_message(
                chat.id,
                welcome_text,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


# ========== Команды для тикетов поддержки ==========

async def cmd_ticket(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Создаёт новый тикет поддержки."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not context.args or len(context.args) < 2:
        await safe_reply_html(
            update.message,
            "🎫 <b>Создание тикета поддержки</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticket [тема] [сообщение]</code>\n\n"
            "💡 <b>Пример:</b>\n"
            "<code>/ticket Проблема с ботом Не работает команда /work</code>\n\n"
            "🔒 Тикеты видны только вам и администраторам."
        )
        return
    
    subject = context.args[0]
    message_text = " ".join(context.args[1:])
    chat_id = update.effective_chat.id if update.effective_chat else None
    
    try:
        ticket_id = await db.create_ticket(user_id, subject, message_text, chat_id)
        
        keyboard = [
            [
                InlineKeyboardButton("📋 Мои тикеты", callback_data="quick_mytickets"),
            ],
        ]
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await safe_reply_html(
            update.message,
            f"✅ <b>Тикет создан!</b>\n\n"
            f"🎫 <b>Номер тикета:</b> <code>#{ticket_id}</code>\n"
            f"📋 <b>Тема:</b> {subject}\n\n"
            f"💬 Администраторы рассмотрят ваш запрос в ближайшее время.",
            reply_markup=reply_markup
        )
        
        # Уведомляем администраторов
        settings: BotSettings = context.application.bot_data["settings"]
        for admin_id in settings.superuser_ids:
            await safe_send_message(
                context.bot,
                admin_id,
                f"🎫 <b>Новый тикет поддержки</b>\n\n"
                f"🆔 <b>Номер:</b> <code>#{ticket_id}</code>\n"
                f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                f"📋 <b>Тема:</b> {subject}\n"
                f"💬 <b>Сообщение:</b> {message_text}\n\n"
                f"🔧 Используйте <code>/tickets</code> для управления тикетами.",
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        logger.error(f"Ошибка при создании тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при создании тикета. Попробуйте позже.")


async def cmd_mytickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает тикеты пользователя."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    status_filter = context.args[0] if context.args else None
    tickets = await db.get_user_tickets(user_id, status_filter)
    
    keyboard = [
        [
            InlineKeyboardButton("🔄 Обновить", callback_data="quick_mytickets"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if not tickets:
        status_text = f" со статусом '{status_filter}'" if status_filter else ""
        await update.message.reply_html(
            f"📭 <b>Ваши тикеты{status_text}</b>\n\n"
            f"У вас пока нет тикетов{status_text}.",
            reply_markup=reply_markup
        )
        return
    
    lines = []
    status_emoji = {"open": "🟢", "in_progress": "🟡", "closed": "🔴", "pending": "🟠"}
    ticket_buttons = []
    
    for ticket in tickets:
        status = ticket.get("status", "open")
        emoji = status_emoji.get(status, "⚪")
        ticket_id = ticket.get("id")
        lines.append(
            f"{emoji} <b>#{ticket_id}</b> — {ticket['subject']}\n"
            f"   📅 {ticket['created_at'][:16] if ticket.get('created_at') else 'N/A'}"
        )
        # Добавляем кнопки для каждого тикета (максимум 5)
        if len(ticket_buttons) < 5:
            ticket_buttons.append(
                InlineKeyboardButton(
                    f"#{ticket_id}",
                    callback_data=f"ticket_view_{ticket_id}"
                )
            )
    
    # Группируем кнопки по 2 в ряд
    if ticket_buttons:
        ticket_keyboard = []
        for i in range(0, len(ticket_buttons), 2):
            row = ticket_buttons[i:i+2]
            ticket_keyboard.append(row)
        ticket_keyboard.append([InlineKeyboardButton("🔄 Обновить", callback_data="quick_mytickets")])
        reply_markup = InlineKeyboardMarkup(ticket_keyboard)
    
    await update.message.reply_html(
        f"📋 <b>Ваши тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Нажмите на номер тикета для просмотра или используйте <code>/ticketreply [номер] [сообщение]</code>",
        reply_markup=reply_markup
    )


async def cmd_ticketreply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет ответ в тикет."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not context.args or len(context.args) < 2:
        await update.message.reply_html(
            "💬 <b>Ответ на тикет</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketreply [номер] [сообщение]</code>\n\n"
            "💡 <b>Пример:</b>\n"
            "<code>/ticketreply 1 Дополнительная информация</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
        message_text = " ".join(context.args[1:])
    except ValueError:
        await update.message.reply_text("❌ Неверный номер тикета.")
        return
    
    ticket = await db.get_ticket(ticket_id)
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    if ticket["user_id"] != user_id:
        # Проверяем, является ли пользователь администратором
        settings: BotSettings = context.application.bot_data["settings"]
        if user_id not in settings.superuser_ids:
            await update.message.reply_text("❌ У вас нет доступа к этому тикету.")
            return
    
    try:
        await db.add_ticket_message(ticket_id, user_id, message_text, is_internal=(user_id != ticket["user_id"]))
        await safe_reply_html(update.message, f"✅ Сообщение добавлено в тикет #{ticket_id}")
        
        # Уведомляем другую сторону
        if user_id == ticket["user_id"]:
            # Пользователь ответил - уведомляем админа
            if ticket.get("assigned_to"):
                await safe_send_message(
                    context.bot,
                    ticket["assigned_to"],
                    f"💬 <b>Новый ответ в тикете #{ticket_id}</b>\n\n"
                    f"👤 <b>Пользователь:</b> <code>{user_id}</code>\n"
                    f"💬 <b>Сообщение:</b> {message_text}",
                    parse_mode=ParseMode.HTML,
                )
        else:
            # Админ ответил - уведомляем пользователя
            await safe_send_message(
                context.bot,
                ticket["user_id"],
                f"💬 <b>Ответ по тикету #{ticket_id}</b>\n\n"
                f"💬 <b>Сообщение:</b> {message_text}",
                parse_mode=ParseMode.HTML,
            )
    except Exception as e:
        logger.error(f"Ошибка при добавлении сообщения в тикет: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении сообщения.")


async def cmd_tickets(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает все тикеты (только для администраторов)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    status_filter = context.args[0] if context.args else None
    tickets = await db.get_all_tickets(status=status_filter, limit=20)
    
    keyboard = [
        [
            InlineKeyboardButton("🟢 Открытые", callback_data="tickets_filter_open"),
            InlineKeyboardButton("🟡 В работе", callback_data="tickets_filter_in_progress"),
        ],
        [
            InlineKeyboardButton("🔴 Закрытые", callback_data="tickets_filter_closed"),
            InlineKeyboardButton("🔄 Обновить", callback_data="tickets_refresh"),
        ],
    ]
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    if not tickets:
        await update.message.reply_html("📭 Нет тикетов.", reply_markup=reply_markup)
        return
    
    lines = []
    status_emoji = {"open": "🟢", "in_progress": "🟡", "closed": "🔴", "pending": "🟠"}
    priority_emoji = {"low": "🟢", "normal": "🟡", "high": "🔴", "urgent": "🚨"}
    ticket_buttons = []
    
    for ticket in tickets:
        status = ticket.get("status", "open")
        priority = ticket.get("priority", "normal")
        emoji_status = status_emoji.get(status, "⚪")
        emoji_priority = priority_emoji.get(priority, "⚪")
        assigned = f"👤 {ticket['assigned_to']}" if ticket.get("assigned_to") else "⏳ Не назначен"
        ticket_id = ticket.get("id")
        lines.append(
            f"{emoji_status} <b>#{ticket_id}</b> {emoji_priority} {ticket['subject']}\n"
            f"   👤 Пользователь: <code>{ticket['user_id']}</code> | {assigned}\n"
            f"   📅 {ticket['created_at'][:16] if ticket.get('created_at') else 'N/A'}"
        )
        # Добавляем кнопки для каждого тикета (максимум 5)
        if len(ticket_buttons) < 5:
            ticket_buttons.append(
                InlineKeyboardButton(
                    f"#{ticket_id}",
                    callback_data=f"ticket_admin_view_{ticket_id}"
                )
            )
    
    # Группируем кнопки тикетов
    if ticket_buttons:
        ticket_keyboard = []
        for i in range(0, len(ticket_buttons), 2):
            row = ticket_buttons[i:i+2]
            ticket_keyboard.append(row)
        ticket_keyboard.append([
            InlineKeyboardButton("🟢 Открытые", callback_data="tickets_filter_open"),
            InlineKeyboardButton("🟡 В работе", callback_data="tickets_filter_in_progress"),
        ])
        ticket_keyboard.append([
            InlineKeyboardButton("🔴 Закрытые", callback_data="tickets_filter_closed"),
            InlineKeyboardButton("🔄 Обновить", callback_data="tickets_refresh"),
        ])
        reply_markup = InlineKeyboardMarkup(ticket_keyboard)
    
    await update.message.reply_html(
        f"📋 <b>Все тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Нажмите на номер тикета для управления",
        reply_markup=reply_markup
    )


async def cmd_ticketclose(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Закрывает тикет (только для администраторов)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "🔒 <b>Закрытие тикета</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketclose [номер]</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
    except ValueError:
        await update.message.reply_text("❌ Неверный номер тикета.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    ticket = await db.get_ticket(ticket_id)
    
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    try:
        await db.update_ticket_status(ticket_id, "closed", assigned_to=user_id)
        await update.message.reply_text(f"✅ Тикет #{ticket_id} закрыт.")
        
        # Уведомляем пользователя
        try:
            await context.bot.send_message(
                ticket["user_id"],
                f"🔒 <b>Тикет #{ticket_id} закрыт</b>\n\n"
                f"📋 <b>Тема:</b> {ticket['subject']}\n\n"
                f"✅ Ваш тикет был закрыт администратором.",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Ошибка при закрытии тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при закрытии тикета.")


# ========== Команды для управления superusers ==========

async def cmd_addsuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Добавление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/addsuperuser [user_id или @username]</code>\n\n"
            "💡 <b>Примеры:</b>\n"
            "<code>/addsuperuser 123456789</code>\n"
            "<code>/addsuperuser @username</code>"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы уже являетесь суперпользователем.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if await db.is_superuser(target_id):
        await update.message.reply_text(f"✅ Пользователь <code>{target_id}</code> уже является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.add_superuser(target_id, added_by=user_id, notes=f"Added by {user_id}")
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь добавлен!</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➕ Добавлен пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем нового superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"🌟 <b>Вы стали суперпользователем!</b>\n\n"
                    f"✅ Вам предоставлены права суперпользователя бота.\n"
                    f"🔧 Теперь вы можете использовать все административные команды.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при добавлении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")


async def cmd_removesuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Удаление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/removesuperuser [user_id или @username]</code>\n\n"
            "⚠️ <b>Внимание:</b> Это действие нельзя отменить!"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы не можете удалить себя из superusers.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not await db.is_superuser(target_id):
        await update.message.reply_text(f"❌ Пользователь <code>{target_id}</code> не является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.remove_superuser(target_id)
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь удалён</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➖ Удалён пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем удалённого superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"⚠️ <b>Права суперпользователя отозваны</b>\n\n"
                    f"❌ Вы больше не являетесь суперпользователем бота.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при удалении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")


async def cmd_listsuperusers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех суперпользователей (только для superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    superusers = await db.get_superusers()
    
    if not superusers:
        await update.message.reply_html("📭 Нет суперпользователей в базе данных.")
        return
    
    lines = []
    for su_id in superusers:
        info = await db.get_superuser_info(su_id)
        added_by = info.get("added_by") if info else None
        added_at = info.get("added_at")[:16] if info and info.get("added_at") else "N/A"
        
        try:
            user_info = await context.bot.get_chat(su_id)
            username = f"@{user_info.username}" if user_info.username else user_info.full_name
        except Exception:
            username = f"ID {su_id}"
        
        added_by_text = f" | Добавлен: <code>{added_by}</code>" if added_by else ""
        lines.append(
            f"🌟 <b>{username}</b> (<code>{su_id}</code>)\n"
            f"   📅 {added_at}{added_by_text}"
        )
    
    await update.message.reply_html(
        f"👑 <b>Список суперпользователей</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте:\n"
        f"<code>/addsuperuser [id]</code> - добавить\n"
        f"<code>/removesuperuser [id]</code> - удалить"
    )


# ========== Команды для управления superusers ==========

async def cmd_addsuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Добавляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Добавление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/addsuperuser [user_id или @username]</code>\n\n"
            "💡 <b>Примеры:</b>\n"
            "<code>/addsuperuser 123456789</code>\n"
            "<code>/addsuperuser @username</code>"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы уже являетесь суперпользователем.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if await db.is_superuser(target_id):
        await update.message.reply_text(f"✅ Пользователь <code>{target_id}</code> уже является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.add_superuser(target_id, added_by=user_id, notes=f"Added by {user_id}")
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь добавлен!</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➕ Добавлен пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем нового superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"🌟 <b>Вы стали суперпользователем!</b>\n\n"
                    f"✅ Вам предоставлены права суперпользователя бота.\n"
                    f"🔧 Теперь вы можете использовать все административные команды.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при добавлении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при добавлении суперпользователя.")


async def cmd_removesuperuser(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Удаляет суперпользователя (только для существующих superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args:
        await update.message.reply_html(
            "👤 <b>Удаление суперпользователя</b>\n\n"
            "📝 <b>Использование:</b> <code>/removesuperuser [user_id или @username]</code>\n\n"
            "⚠️ <b>Внимание:</b> Это действие нельзя отменить!"
        )
        return
    
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        await update.message.reply_text("❌ Не удалось определить ID пользователя.")
        return
    
    if target_id == user_id:
        await update.message.reply_text("❌ Вы не можете удалить себя из superusers.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    if not await db.is_superuser(target_id):
        await update.message.reply_text(f"❌ Пользователь <code>{target_id}</code> не является суперпользователем.", parse_mode=ParseMode.HTML)
        return
    
    try:
        success = await db.remove_superuser(target_id)
        if success:
            # Обновляем superusers в application
            update_superusers = context.application.bot_data.get("update_superusers")
            if update_superusers:
                await update_superusers()
            
            await update.message.reply_html(
                f"✅ <b>Суперпользователь удалён</b>\n\n"
                f"👤 <b>ID:</b> <code>{target_id}</code>\n"
                f"➖ Удалён пользователем: <code>{user_id}</code>"
            )
            
            # Уведомляем удалённого superuser
            try:
                await context.bot.send_message(
                    target_id,
                    f"⚠️ <b>Права суперпользователя отозваны</b>\n\n"
                    f"❌ Вы больше не являетесь суперпользователем бота.",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                pass
        else:
            await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")
    except Exception as e:
        logger.error(f"Ошибка при удалении superuser: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при удалении суперпользователя.")


async def cmd_listsuperusers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает список всех суперпользователей (только для superusers)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    superusers = await db.get_superusers()
    
    if not superusers:
        await update.message.reply_html("📭 Нет суперпользователей в базе данных.")
        return
    
    lines = []
    for su_id in superusers:
        info = await db.get_superuser_info(su_id)
        added_by = info.get("added_by") if info else None
        added_at = info.get("added_at")[:16] if info and info.get("added_at") else "N/A"
        
        try:
            user_info = await context.bot.get_chat(su_id)
            username = f"@{user_info.username}" if user_info.username else user_info.full_name
        except Exception:
            username = f"ID {su_id}"
        
        added_by_text = f" | Добавлен: <code>{added_by}</code>" if added_by else ""
        lines.append(
            f"🌟 <b>{username}</b> (<code>{su_id}</code>)\n"
            f"   📅 {added_at}{added_by_text}"
        )
    
    await update.message.reply_html(
        f"👑 <b>Список суперпользователей</b>\n\n" + "\n\n".join(lines) + "\n\n"
        f"💡 Используйте:\n"
        f"<code>/addsuperuser [id]</code> - добавить\n"
        f"<code>/removesuperuser [id]</code> - удалить"
    )


async def cmd_ticketassign(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Назначает тикет администратору (только для суперпользователей)."""
    if not update.message or not update.effective_user:
        return
    
    user_id = update.effective_user.id
    settings: BotSettings = context.application.bot_data["settings"]
    
    if user_id not in settings.superuser_ids:
        await update.message.reply_text("❌ У вас нет доступа к этой команде.")
        return
    
    if not context.args or len(context.args) < 2:
        await update.message.reply_html(
            "👤 <b>Назначение тикета</b>\n\n"
            "📝 <b>Использование:</b> <code>/ticketassign [номер] [admin_id]</code>"
        )
        return
    
    try:
        ticket_id = int(context.args[0])
        admin_id = int(context.args[1])
    except ValueError:
        await update.message.reply_text("❌ Неверные параметры.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    ticket = await db.get_ticket(ticket_id)
    
    if not ticket:
        await update.message.reply_text("❌ Тикет не найден.")
        return
    
    try:
        await db.assign_ticket(ticket_id, admin_id)
        await db.update_ticket_status(ticket_id, "in_progress", assigned_to=admin_id)
        await update.message.reply_text(f"✅ Тикет #{ticket_id} назначен администратору {admin_id}.")
        
        # Уведомляем назначенного администратора
        try:
            await context.bot.send_message(
                admin_id,
                f"🎫 <b>Тикет назначен вам</b>\n\n"
                f"🆔 <b>Номер:</b> <code>#{ticket_id}</code>\n"
                f"📋 <b>Тема:</b> {ticket['subject']}\n"
                f"👤 <b>Пользователь:</b> <code>{ticket['user_id']}</code>",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass
    except Exception as e:
        logger.error(f"Ошибка при назначении тикета: {e}", exc_info=True)
        await update.message.reply_text("❌ Ошибка при назначении тикета.")


# ==================== УДАЛЕНИЕ ССЫЛОК И ПЕРЕСЫЛОК ====================

def has_links(text: str | None) -> bool:
    """Проверяет, содержит ли текст ссылки"""
    if not text:
        return False
    
    # Паттерны для различных типов ссылок (исключая упоминания пользователей)
    url_patterns = [
        r'http[s]?://(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+',
        r'www\.(?:[a-zA-Z]|[0-9]|[$-_@.&+]|[!*\\(\\),]|(?:%[0-9a-fA-F][0-9a-fA-F]))+',
        r'[a-zA-Z0-9-]+\.[a-zA-Z]{2,}(?:/[^\s]*)?',  # домены типа example.com
        r't\.me/[a-zA-Z0-9_]+',  # ссылки на Telegram
    ]
    
    for pattern in url_patterns:
        if re.search(pattern, text, re.IGNORECASE):
            return True
    
    return False


async def update_message_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обновляет статистику сообщений пользователя (вызывается для всех сообщений)"""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    
    if not message or not chat or not user:
        return
    
    # Пропускаем сообщения от ботов
    if user.is_bot:
        return
    
    # Для приватных чатов используем user.id как chat_id
    chat_id = chat.id if chat.type != "private" else user.id
    
    db: ModerationDatabase = context.application.bot_data.get("db")
    if not db:
        return
    
    # Обновляем статистику активности пользователя (для всех сообщений)
    try:
        await db.update_user_activity(user.id, chat_id)
    except Exception as e:
        logger.error(f"Ошибка при обновлении статистики сообщений: {e}", exc_info=True)


async def check_and_delete_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Проверяет сообщение на ссылки и пересылки, удаляет при необходимости"""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    
    if not message or not chat or not user:
        return
    
    # Пропускаем приватные чаты
    if chat.type == "private":
        return
    
    # Пропускаем сообщения от ботов
    if user.is_bot:
        return
    
    # Проверяем права бота на удаление сообщений
    try:
        bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if bot_member.status not in [ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.CREATOR]:
            return  # Бот не админ, не может удалять сообщения
        if not bot_member.can_delete_messages:
            return  # У бота нет прав на удаление сообщений
    except Exception:
        return  # Не удалось проверить права
    
    db: ModerationDatabase = context.application.bot_data.get("db")
    if not db:
        return
    
    # Получаем настройки чата
    settings = await db.get_chat_settings(chat.id)
    
    should_delete = False
    reason = ""
    
    # Проверяем пересылки из других каналов
    if settings.get("delete_forwards", False):
        # Проверяем, является ли сообщение пересылкой
        if message.forward_from_chat:
            # Проверяем, что это пересылка из другого канала/чата
            if message.forward_from_chat.id != chat.id:
                should_delete = True
                reason = "пересылка из другого канала"
        elif message.forward_from:
            # Пересылка от пользователя (не из канала)
            # Можно настроить удаление всех пересылок или только из каналов
            # Для простоты удаляем все пересылки
            should_delete = True
            reason = "пересылка сообщения"
    
    # Проверяем ссылки в тексте
    if settings.get("delete_links", False):
        # Проверяем текст сообщения
        if message.text and has_links(message.text):
            should_delete = True
            reason = "ссылка в сообщении"
        # Проверяем подпись к медиа
        elif message.caption and has_links(message.caption):
            should_delete = True
            reason = "ссылка в подписи"
        # Проверяем entities (ссылки в форматированном тексте)
        elif message.entities:
            for entity in message.entities:
                if entity.type in ["url", "text_link"]:
                    should_delete = True
                    reason = "ссылка в сообщении"
                    break
    
    # Удаляем сообщение, если нужно
    if should_delete:
        try:
            await message.delete()
            logger.info(f"Удалено сообщение в чате {chat.id} от пользователя {user.id}: {reason}")
            
            # Логируем действие
            try:
                await db.log_action(
                    action="auto_delete_message",
                    target_user_id=user.id,
                    moderator_id=0,  # Автоматическое удаление
                    metadata=f"Причина: {reason}",
                )
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"Не удалось удалить сообщение в чате {chat.id}: {e}")


@error_handler("antilink")
async def cmd_antilink(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Управление удалением ссылок"""
    if not await ensure_privileged(update, context, min_level=ADMIN_LEVEL_ADMIN):
        return
    
    chat = update.effective_chat
    message = update.effective_message
    
    if not chat or not message:
        return
    
    if chat.type == "private":
        await message.reply_html("❌ Эта команда работает только в группах!")
        return
    
    args = context.args or []
    
    db: ModerationDatabase = context.application.bot_data.get("db")
    if not db:
        await message.reply_html("❌ Ошибка: база данных недоступна")
        return
    
    if not args:
        # Показываем текущие настройки с кнопками
        settings = await db.get_chat_settings(chat.id)
        links_enabled = settings.get("delete_links", False)
        forwards_enabled = settings.get("delete_forwards", False)
        
        status_links = "✅ Включено" if links_enabled else "❌ Выключено"
        status_forwards = "✅ Включено" if forwards_enabled else "❌ Выключено"
        
        # Создаём кнопки
        keyboard = []
        keyboard.append([
            InlineKeyboardButton(
                "🔗 " + ("Выключить ссылки" if links_enabled else "Включить ссылки"),
                callback_data=f"antilink_toggle_links_{chat.id}"
            )
        ])
        keyboard.append([
            InlineKeyboardButton(
                "📤 " + ("Выключить пересылки" if forwards_enabled else "Включить пересылки"),
                callback_data=f"antilink_toggle_forwards_{chat.id}"
            )
        ])
        
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await message.reply_html(
            f"🔗 <b>Настройки удаления</b>\n\n"
            f"🔗 Удаление ссылок: {status_links}\n"
            f"📤 Удаление пересылок: {status_forwards}\n\n"
            f"💡 Используйте кнопки ниже для управления:",
            reply_markup=reply_markup
        )
        return
    
    if len(args) < 2:
        await message.reply_html(
            "❌ <b>Неверный формат</b>\n\n"
            "💡 Используйте:\n"
            "• <code>/antilink links on/off</code>\n"
            "• <code>/antilink forwards on/off</code>"
        )
        return
    
    setting_type = args[0].lower()
    value_str = args[1].lower()
    
    if value_str not in ["on", "off", "1", "0", "true", "false", "вкл", "выкл"]:
        await message.reply_html("❌ Неверное значение. Используйте 'on' или 'off'")
        return
    
    value = value_str in ["on", "1", "true", "вкл"]
    
    if setting_type == "links":
        await db.set_chat_setting(chat.id, "delete_links", value)
        status = "включено" if value else "выключено"
        await message.reply_html(f"✅ Удаление ссылок {status}")
    elif setting_type == "forwards":
        await db.set_chat_setting(chat.id, "delete_forwards", value)
        status = "включено" if value else "выключено"
        await message.reply_html(f"✅ Удаление пересылок {status}")
    else:
        await message.reply_html(
            "❌ Неизвестный тип настройки\n\n"
            "💡 Доступные типы: <code>links</code>, <code>forwards</code>"
        )


# ==================== CALLBACK ОБРАБОТЧИКИ ДЛЯ КНОПОК ====================

@rate_limit()
@filter_old_messages
async def antilink_toggle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик переключения настроек antilink"""
    query = update.callback_query
    if not query:
        return
    
    await query.answer()
    
    # Проверяем права
    user = update.effective_user
    if not user:
        return
    
    # Парсим callback_data: antilink_toggle_links_{chat_id} или antilink_toggle_forwards_{chat_id}
    # Формат: antilink_toggle_{type}_{chat_id}
    if not query.data.startswith("antilink_toggle_"):
        await query.answer("❌ Ошибка в данных", show_alert=True)
        return
    
    # Убираем префикс "antilink_toggle_"
    rest = query.data[len("antilink_toggle_"):]
    parts = rest.split("_", 1)  # Разделяем на тип и chat_id
    
    if len(parts) < 2:
        await query.answer("❌ Ошибка в данных", show_alert=True)
        return
    
    setting_type = parts[0]  # "links" или "forwards"
    chat_id = int(parts[1])
    
    # Проверяем права пользователя
    chat = update.effective_chat
    if not chat:
        return
    
    user_level = await get_user_level(user.id, chat_id, context)
    if user_level < ADMIN_LEVEL_ADMIN:
        await query.answer("❌ Недостаточно прав", show_alert=True)
        return
    
    db: ModerationDatabase = context.application.bot_data.get("db")
    if not db:
        await query.answer("❌ Ошибка: база данных недоступна", show_alert=True)
        return
    
    # Получаем текущее значение и переключаем
    settings = await db.get_chat_settings(chat_id)
    current_value = settings.get("delete_links" if setting_type == "links" else "delete_forwards", False)
    new_value = not current_value
    
    # Сохраняем новое значение
    await db.set_chat_setting(chat_id, f"delete_{setting_type}", new_value)
    
    # Обновляем сообщение
    settings = await db.get_chat_settings(chat_id)
    links_enabled = settings.get("delete_links", False)
    forwards_enabled = settings.get("delete_forwards", False)
    
    status_links = "✅ Включено" if links_enabled else "❌ Выключено"
    status_forwards = "✅ Включено" if forwards_enabled else "❌ Выключено"
    
    # Обновляем кнопки
    keyboard = []
    keyboard.append([
        InlineKeyboardButton(
            "🔗 " + ("Выключить ссылки" if links_enabled else "Включить ссылки"),
            callback_data=f"antilink_toggle_links_{chat_id}"
        )
    ])
    keyboard.append([
        InlineKeyboardButton(
            "📤 " + ("Выключить пересылки" if forwards_enabled else "Включить пересылки"),
            callback_data=f"antilink_toggle_forwards_{chat_id}"
        )
    ])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    try:
        await query.edit_message_text(
            f"🔗 <b>Настройки удаления</b>\n\n"
            f"🔗 Удаление ссылок: {status_links}\n"
            f"📤 Удаление пересылок: {status_forwards}\n\n"
            f"💡 Используйте кнопки ниже для управления:",
            reply_markup=reply_markup,
            parse_mode=ParseMode.HTML
        )
    except Exception as e:
        logger.error(f"Ошибка при обновлении сообщения antilink: {e}")


@rate_limit()
@filter_old_messages
async def unban_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик кнопки разбанивания"""
    query = update.callback_query
    if not query:
        return
    
    await query.answer()
    
    # Парсим callback_data: unban_user_{chat_id}_{user_id}
    parts = query.data.split("_")
    if len(parts) < 4:
        await query.answer("❌ Ошибка в данных", show_alert=True)
        return
    
    chat_id = int(parts[2])
    target_user_id = int(parts[3])
    
    # Проверяем права
    user = update.effective_user
    if not user:
        return
    
    user_level = await get_user_level(user.id, chat_id, context)
    if user_level < ADMIN_LEVEL_SENIOR_MODERATOR:
        await query.answer("❌ Недостаточно прав для разбанивания", show_alert=True)
        return
    
    try:
        # Разбаниваем пользователя
        await context.bot.unban_chat_member(chat_id, target_user_id, only_if_banned=True)
        
        db: ModerationDatabase = context.application.bot_data.get("db")
        if db:
            await db.remove_from_blacklist(target_user_id)
            await db.log_action("unban", target_user_id, user.id)
        
        # Получаем информацию о пользователе
        try:
            target_user = await context.bot.get_chat_member(chat_id, target_user_id)
            user_name = target_user.user.full_name
            username = target_user.user.username
        except Exception:
            user_name = f"ID {target_user_id}"
            username = None
        
        username_text = f"@{username}" if username else f"<code>{target_user_id}</code>"
        
        # Обновляем сообщение
        await query.edit_message_text(
            f"✅ <b>Пользователь разбанен</b>\n\n"
            f"👤 <b>{user_name}</b>\n"
            f"🆔 {username_text}\n"
            f"♻️ Удалён из чёрного списка",
            parse_mode=ParseMode.HTML
        )
        
        # Отправляем уведомление в личку
        try:
            chat = await context.bot.get_chat(chat_id)
            chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
            await send_private_notification(
                context,
                target_user_id,
                f"✅ <b>Вы были разбанены</b>\n\n"
                f"♻️ Вы удалены из чёрного списка и можете вернуться в чат.",
                chat_title,
            )
        except Exception:
            pass
            
    except Exception as e:
        logger.error(f"Ошибка при разбанивании через callback: {e}")
        await query.answer("❌ Ошибка при разбанивании", show_alert=True)


@rate_limit()
@filter_old_messages
async def unmute_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик кнопки размучивания"""
    query = update.callback_query
    if not query:
        return
    
    await query.answer()
    
    # Парсим callback_data: unmute_user_{chat_id}_{user_id}
    parts = query.data.split("_")
    if len(parts) < 4:
        await query.answer("❌ Ошибка в данных", show_alert=True)
        return
    
    chat_id = int(parts[2])
    target_user_id = int(parts[3])
    
    # Проверяем права
    user = update.effective_user
    if not user:
        return
    
    user_level = await get_user_level(user.id, chat_id, context)
    if user_level < ADMIN_LEVEL_MODERATOR:
        await query.answer("❌ Недостаточно прав для размучивания", show_alert=True)
        return
    
    try:
        # Размучиваем пользователя
        await _lift_restrictions(context, chat_id, target_user_id)
        
        db: ModerationDatabase = context.application.bot_data.get("db")
        if db:
            await db.remove_mute(target_user_id, chat_id)
            await db.log_action("unmute", target_user_id, user.id)
        
        # Отменяем запланированное размучивание, если есть
        job_name = f"unmute:{chat_id}:{target_user_id}"
        if context.job_queue:
            for job in context.job_queue.jobs():
                if job.name == job_name:
                    job.schedule_removal()
                    break
        
        # Получаем информацию о пользователе
        try:
            target_user = await context.bot.get_chat_member(chat_id, target_user_id)
            user_name = target_user.user.full_name
            username = target_user.user.username
        except Exception:
            user_name = f"ID {target_user_id}"
            username = None
        
        username_text = f"@{username}" if username else f"<code>{target_user_id}</code>"
        
        # Обновляем сообщение
        await query.edit_message_text(
            f"🔊 <b>Пользователь размучен</b>\n\n"
            f"👤 <b>{user_name}</b>\n"
            f"🆔 {username_text}\n"
            f"✅ Ограничения сняты",
            parse_mode=ParseMode.HTML
        )
        
        # Отправляем уведомление в личку
        try:
            chat = await context.bot.get_chat(chat_id)
            chat_title = chat.title if hasattr(chat, 'title') and chat.title else None
            await send_private_notification(
                context,
                target_user_id,
                f"🔊 <b>Вы были размучены</b>\n\n"
                f"✅ Ограничения сняты, вы можете снова писать в чат.",
                chat_title,
            )
        except Exception:
            pass
            
    except Exception as e:
        logger.error(f"Ошибка при размучивании через callback: {e}")
        await query.answer("❌ Ошибка при размучивании", show_alert=True)


async def watch_new_member(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    member = update.chat_member
    if not member:
        return

    if member.new_chat_member.status not in {ChatMemberStatus.MEMBER, ChatMemberStatus.RESTRICTED}:
        return

    user_id = member.new_chat_member.user.id
    chat_id = member.chat.id

    db: ModerationDatabase = context.application.bot_data["db"]
    
    # Инициализируем статистику пользователя (если он не бот)
    if not member.new_chat_member.user.is_bot:
        await db.init_user_stats(user_id, chat_id)
    
    if await db.is_blacklisted(user_id):
        await context.bot.ban_chat_member(chat_id, user_id)
        await db.log_action("auto_ban_rejoin", user_id, moderator_id=0)

        try:
            await context.bot.send_message(
                chat_id,
                f"🛑 <b>Автоматический бан</b>\n\n"
                f"👤 Пользователь <code>{user_id}</code> попытался вернуться в чат,\n"
                f"но числится в чёрном списке.\n\n"
                f"🚫 Бан применён автоматически",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            pass


# ==================== ИГРА МАФИЯ ====================

@error_handler("mafia")
async def cmd_mafia(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Команда для управления игрой Мафия"""
    chat = update.effective_chat
    user = update.effective_user
    message = update.effective_message
    
    if not chat or not user or not message:
        return
    
    if chat.type == "private":
        await message.reply_html("❌ Игра Мафия доступна только в группах!")
        return
    
    args = context.args or []
    
    if not args:
        # Показываем статус игры или меню
        if chat.id in active_games:
            game = active_games[chat.id]
            if game.phase.value == "waiting":
                players_list = "\n".join([f"• {p.username}" for p in game.players.values()])
                await message.reply_html(
                    f"🎮 <b>Игра Мафия</b>\n\n"
                    f"⏳ Ожидание игроков...\n\n"
                    f"👥 Игроков: {len(game.players)}/15\n\n"
                    f"📋 <b>Участники:</b>\n{players_list}\n\n"
                    f"💡 Используйте:\n"
                    f"• <code>/mafia join</code> — присоединиться\n"
                    f"• <code>/mafia start</code> — начать игру (минимум 4 игрока)\n"
                    f"• <code>/mafia leave</code> — покинуть игру"
                )
            else:
                await message.reply_html("🎮 Игра уже идёт! Используйте /mafia status для информации.")
        else:
            await message.reply_html(
                f"🎮 <b>Игра Мафия</b>\n\n"
                f"🎭 Классическая игра с ролями: мафия, шериф, доктор и мирные жители.\n\n"
                f"💡 Команды:\n"
                f"• <code>/mafia create</code> — создать игру\n"
                f"• <code>/mafia join</code> — присоединиться\n"
                f"• <code>/mafia start</code> — начать игру\n"
                f"• <code>/mafia leave</code> — покинуть игру\n"
                f"• <code>/mafia status</code> — статус игры"
            )
        return
    
    command = args[0].lower()
    
    if command == "create":
        if chat.id in active_games:
            await message.reply_html("❌ Игра уже создана!")
            return
        
        game = await start_mafia_game(chat.id)
        if game:
            await message.reply_html(
                "🎮 <b>Игра Мафия создана!</b>\n\n"
                "👥 Используйте <code>/mafia join</code> чтобы присоединиться\n"
                "▶️ Используйте <code>/mafia start</code> чтобы начать (минимум 4 игрока)"
            )
    
    elif command == "join":
        if chat.id not in active_games:
            await message.reply_html("❌ Игра не создана! Используйте <code>/mafia create</code>")
            return
        
        username = user.username or user.first_name or f"User {user.id}"
        success = await join_mafia_game(chat.id, user.id, username)
        
        if success:
            game = active_games[chat.id]
            await message.reply_html(
                f"✅ <b>{username}</b> присоединился к игре!\n\n"
                f"👥 Игроков: {len(game.players)}/15"
            )
        else:
            await message.reply_html("❌ Не удалось присоединиться. Возможно, игра уже началась или вы уже в игре.")
    
    elif command == "leave":
        if chat.id not in active_games:
            await message.reply_html("❌ Игра не создана!")
            return
        
        success = await leave_mafia_game(chat.id, user.id)
        if success:
            await message.reply_html("👋 Вы покинули игру.")
        else:
            await message.reply_html("❌ Не удалось покинуть игру. Возможно, игра уже началась.")
    
    elif command == "start":
        if chat.id not in active_games:
            await message.reply_html("❌ Игра не создана!")
            return
        
        game = active_games[chat.id]
        if game.phase.value != "waiting":
            await message.reply_html("❌ Игра уже идёт!")
            return
        
        success = await start_mafia_round(game)
        if success:
            # Отправляем информацию о начале игры
            result = await process_night_phase(game)
            msg = await message.reply_html(result)
            game.message_id = msg.message_id
            
            # Отправляем роли в личку каждому игроку
            for player in game.players.values():
                role_name = {
                    MafiaRole.MAFIA: "🔴 Мафия",
                    MafiaRole.SHERIFF: "👮 Шериф",
                    MafiaRole.DOCTOR: "⚕️ Доктор",
                    MafiaRole.CIVILIAN: "🟢 Мирный житель"
                }.get(player.role, "❓ Неизвестно")
                
                try:
                    await context.bot.send_message(
                        player.user_id,
                        f"🎭 <b>Ваша роль:</b> {role_name}\n\n"
                        f"🎮 Игра началась в чате {chat.title or 'группе'}!",
                        parse_mode=ParseMode.HTML
                    )
                except Exception:
                    pass
        else:
            await message.reply_html("❌ Недостаточно игроков! Минимум 4 игрока.")
    
    elif command == "status":
        if chat.id not in active_games:
            await message.reply_html("❌ Игра не создана!")
            return
        
        game = active_games[chat.id]
        alive = get_alive_players(game)
        
        if game.phase.value == "finished":
            await message.reply_html("🎮 Игра завершена!")
        else:
            await message.reply_html(
                f"🎮 <b>Статус игры</b>\n\n"
                f"📊 Фаза: {game.phase.value}\n"
                f"📅 День: {game.day_number}\n"
                f"👥 Живых игроков: {len(alive)}\n"
                f"👥 Всего игроков: {len(game.players)}"
            )
    else:
        await message.reply_html("❌ Неизвестная команда. Используйте /mafia для справки.")


# ==================== ПОЛЕЗНЫЕ КОМАНДЫ ====================

@error_handler("quiz")
async def cmd_quiz(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Викторина"""
    quiz = get_random_quiz()
    
    options_text = "\n".join([f"{i+1}. {opt}" for i, opt in enumerate(quiz["options"])])
    
    keyboard = []
    correct_answer = quiz["correct"]
    for i in range(len(quiz["options"])):
        keyboard.append([InlineKeyboardButton(
            f"{i+1}. {quiz['options'][i]}",
            callback_data=f"quiz_answer_{i}_{correct_answer}"
        )])
    
    reply_markup = InlineKeyboardMarkup(keyboard)
    
    await update.message.reply_html(
        f"❓ <b>Викторина</b>\n\n"
        f"📝 {quiz['question']}\n\n"
        f"{options_text}",
        reply_markup=reply_markup
    )


@rate_limit()
@filter_old_messages
async def quiz_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик ответов викторины"""
    query = update.callback_query
    if not query:
        return
    
    await query.answer()
    
    # Получаем номер ответа и правильный ответ
    parts = query.data.split("_")
    answer_num = int(parts[2])
    correct_answer = int(parts[3])
    
    if answer_num == correct_answer:
        await query.edit_message_text("✅ <b>Правильно!</b> 🎉", parse_mode=ParseMode.HTML)
    else:
        await query.edit_message_text(f"❌ <b>Неправильно!</b>\n\n✅ Правильный ответ: {correct_answer + 1}", parse_mode=ParseMode.HTML)


@error_handler("weather")
async def cmd_weather(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Погода для города"""
    args = context.args or []
    
    if not args:
        await update.message.reply_html(
            "🌤️ <b>Погода</b>\n\n"
            "💡 Используйте: <code>/weather [город]</code>\n"
            "💡 Пример: <code>/weather Москва</code>"
        )
        return
    
    city = " ".join(args)
    weather = await get_weather(city)
    
    if weather:
        await update.message.reply_html(weather)
    else:
        await update.message.reply_html("❌ Не удалось получить погоду.")


@error_handler("convert")
async def cmd_convert(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Конвертер валют"""
    args = context.args or []
    
    if len(args) < 3:
        await update.message.reply_html(
            "💱 <b>Конвертер валют</b>\n\n"
            "💡 Используйте: <code>/convert [сумма] [из] [в]</code>\n"
            "💡 Пример: <code>/convert 100 USD RUB</code>\n\n"
            "📊 Доступные валюты: USD, EUR, RUB, GBP, JPY, CNY, KZT, UAH"
        )
        return
    
    try:
        amount = float(args[0])
        from_curr = args[1].upper()
        to_curr = args[2].upper()
        
        result = await convert_currency(amount, from_curr, to_curr)
        
        if result is not None:
            await update.message.reply_html(
                f"💱 <b>Конвертация</b>\n\n"
                f"💰 {amount} {from_curr} = {result} {to_curr}"
            )
        else:
            await update.message.reply_html("❌ Неверная валюта. Используйте /convert для справки.")
    except ValueError:
        await update.message.reply_html("❌ Неверная сумма.")


@error_handler("password")
async def cmd_password(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Генератор паролей"""
    args = context.args or []
    
    length = 12
    include_symbols = True
    
    if args:
        try:
            length = int(args[0])
            if length < 4:
                length = 4
            if length > 50:
                length = 50
        except ValueError:
            pass
        
        if len(args) > 1 and args[1].lower() in ["no", "false", "0"]:
            include_symbols = False
    
    password = generate_password(length, include_symbols)
    
    await update.message.reply_html(
        f"🔐 <b>Сгенерированный пароль</b>\n\n"
        f"🔑 <code>{password}</code>\n\n"
        f"📏 Длина: {length} символов\n"
        f"💡 Сохраните пароль в безопасном месте!"
    )


@error_handler("random")
async def cmd_random(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Генератор случайных чисел"""
    args = context.args or []
    
    min_num = 1
    max_num = 100
    
    if len(args) >= 2:
        try:
            min_num = int(args[0])
            max_num = int(args[1])
        except ValueError:
            pass
    elif len(args) == 1:
        try:
            max_num = int(args[0])
        except ValueError:
            pass
    
    number = generate_random_number(min_num, max_num)
    
    await update.message.reply_html(
        f"🎲 <b>Случайное число</b>\n\n"
        f"🔢 <b>{number}</b>\n\n"
        f"📊 Диапазон: {min_num} - {max_num}"
    )


@error_handler("coin")
async def cmd_coin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Подбросить монетку"""
    result = flip_coin()
    await update.message.reply_html(f"🪙 <b>Монетка</b>\n\n{result}")


@error_handler("dice")
async def cmd_dice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Бросить кубик"""
    args = context.args or []
    
    sides = 6
    if args:
        try:
            sides = int(args[0])
        except ValueError:
            pass
    
    number = roll_dice(sides)
    
    await update.message.reply_html(
        f"🎲 <b>Кубик</b>\n\n"
        f"🔢 Выпало: <b>{number}</b>\n"
        f"📊 Граней: {sides}"
    )


@error_handler("advice")
async def cmd_advice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Случайный совет"""
    advice = get_random_advice()
    await update.message.reply_html(advice)


@error_handler("fact")
async def cmd_fact(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Случайный факт"""
    fact = get_random_fact()
    await update.message.reply_html(fact)


@error_handler("profile")
async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает профиль пользователя с статистикой активности"""
    message = update.effective_message
    chat = update.effective_chat
    user = update.effective_user
    
    if not message or not chat or not user:
        return
    
    # Определяем, чей профиль показывать
    target_id = await get_user_id_from_input(update, context, arg_index=0)
    if not target_id:
        target_id = user.id  # Показываем свой профиль
    
    # Для личных сообщений используем chat_id = user_id
    chat_id = chat.id if chat.type != "private" else user.id
    
    # Пропускаем приватные чаты для чужих профилей
    if chat.type == "private" and target_id != user.id:
        await message.reply_html("❌ В личных сообщениях можно просматривать только свой профиль.")
        return
    
    db: ModerationDatabase = context.application.bot_data["db"]
    
    # Инициализируем статистику, если её нет
    stats = await db.get_user_stats(target_id, chat_id)
    if not stats:
        # Если статистики нет, инициализируем её
        await db.init_user_stats(target_id, chat_id)
        stats = await db.get_user_stats(target_id, chat_id)
    
    # Получаем информацию о пользователе
    try:
        if chat.type == "private":
            target_user = await context.bot.get_chat(target_id)
            target_name = target_user.first_name if hasattr(target_user, 'first_name') else f"ID {target_id}"
            username = target_user.username if hasattr(target_user, 'username') else None
            is_bot = target_user.is_bot if hasattr(target_user, 'is_bot') else False
        else:
            target_user = await context.bot.get_chat_member(chat.id, target_id)
            target_name = target_user.user.full_name
            username = target_user.user.username
            is_bot = target_user.user.is_bot
    except Exception:
        target_name = f"ID {target_id}"
        username = None
        is_bot = False
    
    # Получаем уровень пользователя
    user_level = await get_user_level(target_id, chat_id, context)
    level_name = LEVEL_NAMES.get(user_level, f"Уровень {user_level}")
    
    # Получаем информацию о наказаниях
    punishments_info = await db.get_user_punishments(target_id, chat_id)
    
    # Получаем баланс (если есть)
    economy_db: EconomyDatabase = context.application.bot_data.get("economy_db")
    balance = 0
    if economy_db:
        try:
            balance = await economy_db.get_balance(target_id)
        except Exception:
            pass
    
    username_text = f"@{username}" if username else f"<code>{target_id}</code>"
    
    # Формируем текст профиля
    if stats:
        first_seen = stats.get("first_seen", "Неизвестно")
        last_seen = stats.get("last_seen", "Неизвестно")
        message_count = stats.get("message_count", 0)
        warnings_count = stats.get("warnings_count", 0)
        mutes_count = stats.get("mutes_count", 0)
        bans_count = stats.get("bans_count", 0)
        
        # Форматируем даты
        try:
            if first_seen and first_seen != "Неизвестно" and str(first_seen) != "None":
                if isinstance(first_seen, str):
                    first_seen_dt = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
                    first_seen = first_seen_dt.strftime("%d.%m.%Y %H:%M")
                else:
                    first_seen = str(first_seen)
            else:
                first_seen = "Неизвестно"
        except Exception:
            first_seen = "Неизвестно"
        
        try:
            if last_seen and last_seen != "Неизвестно" and str(last_seen) != "None":
                if isinstance(last_seen, str):
                    last_seen_dt = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
                    last_seen = last_seen_dt.strftime("%d.%m.%Y %H:%M")
                else:
                    last_seen = str(last_seen)
            else:
                last_seen = "Неизвестно"
        except Exception:
            last_seen = "Неизвестно"
        
        profile_text = (
            f"👤 <b>Профиль пользователя</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Имя:</b> {target_name}\n"
            f"🆔 <b>ID:</b> {username_text}\n"
            f"📊 <b>Уровень:</b> {level_name}\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"📈 <b>Активность:</b>\n"
            f"📅 <b>Первый вход:</b> {first_seen}\n"
            f"🕐 <b>Последняя активность:</b> {last_seen}\n"
            f"💬 <b>Сообщений:</b> <b>{message_count:,}</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"⚠️ <b>Наказания:</b>\n"
            f"🔇 <b>Мутов:</b> {mutes_count}\n"
            f"🚫 <b>Банов:</b> {bans_count}\n"
            f"⚠️ <b>Предупреждений:</b> {warnings_count}\n"
        )
        
        if balance > 0:
            profile_text += f"\n━━━━━━━━━━━━━━━━━━━━\n"
            profile_text += f"💰 <b>Баланс:</b> <b>{balance:,}</b> монет\n"
        
        # Добавляем информацию о последних наказаниях (история)
        if punishments_info.get("punishments"):
            recent_punishments = punishments_info["punishments"][:5]  # Последние 5
            if recent_punishments:
                profile_text += f"\n━━━━━━━━━━━━━━━━━━━━\n"
                profile_text += f"📋 <b>История наказаний:</b>\n"
                for pun in recent_punishments:
                    action_emoji = {
                        "mute": "🔇",
                        "ban": "🚫",
                        "unmute": "🔊",
                        "unban": "✅",
                        "warn": "⚠️",
                        "auto_ban_rejoin": "🔄"
                    }.get(pun.get("action", ""), "⚪")
                    action_name = {
                        "mute": "Мут",
                        "ban": "Бан",
                        "unmute": "Размут",
                        "unban": "Разбан",
                        "warn": "Предупреждение",
                        "auto_ban_rejoin": "Автобан (ре-джойн)"
                    }.get(pun.get("action", ""), pun.get("action", ""))
                    
                    created_at = pun.get("created_at", "")
                    if created_at:
                        try:
                            created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                            created_at = created_dt.strftime("%d.%m.%Y %H:%M")
                        except Exception:
                            pass
                    
                    # Добавляем причину, если есть
                    metadata = pun.get("metadata", "")
                    reason = ""
                    if metadata:
                        try:
                            import json
                            meta_dict = json.loads(metadata) if isinstance(metadata, str) else metadata
                            reason = meta_dict.get("reason", "")
                            if reason and len(reason) > 30:
                                reason = reason[:30] + "..."
                        except Exception:
                            pass
                    
                    if reason:
                        profile_text += f"{action_emoji} <b>{action_name}</b> — {created_at}\n   └ {reason}\n"
                    else:
                        profile_text += f"{action_emoji} <b>{action_name}</b> — {created_at}\n"
    else:
        # Пользователь не найден в статистике
        profile_text = (
            f"👤 <b>Профиль пользователя</b>\n\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Имя:</b> {target_name}\n"
            f"🆔 <b>ID:</b> {username_text}\n"
            f"📊 <b>Уровень:</b> {level_name}\n\n"
            f"📭 <b>Статистика отсутствует</b>\n"
            f"Пользователь ещё не был активен в этом чате."
        )
    
    # Создаём кнопки
    keyboard = []
    if target_id == user.id:
        keyboard.append([
            InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
            InlineKeyboardButton("📊 Топ", callback_data="quick_top"),
        ])
    else:
        # Кнопки для просмотра чужого профиля (если есть права)
        if chat.type != "private":
            user_level = await get_user_level(user.id, chat.id, context)
            if user_level >= ADMIN_LEVEL_MODERATOR:
                keyboard.append([
                    InlineKeyboardButton("🔇 Мут", callback_data=f"profile_mute_{target_id}"),
                    InlineKeyboardButton("🚫 Бан", callback_data=f"profile_ban_{target_id}"),
                ])
    
    keyboard.append([
        InlineKeyboardButton("🔄 Обновить", callback_data=f"profile_refresh_{target_id}"),
    ])
    
    reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None
    
    # Отправляем сообщение с обработкой сетевых ошибок
    max_retries = 3
    for attempt in range(max_retries):
        try:
            await message.reply_html(
                profile_text,
                reply_markup=reply_markup
            )
            break
        except (NetworkError, TimedOut) as e:
            if attempt < max_retries - 1:
                await asyncio.sleep(1 * (attempt + 1))  # Экспоненциальная задержка
                continue
            else:
                logger.error(f"Не удалось отправить профиль после {max_retries} попыток: {e}")
                try:
                    await message.reply_text("❌ Произошла ошибка при отправке профиля. Попробуйте позже.")
                except Exception:
                    pass
        except RetryAfter as e:
            await asyncio.sleep(e.retry_after)
            continue
        except Exception as e:
            logger.error(f"Ошибка при отправке профиля: {e}", exc_info=True)
            try:
                await message.reply_text("❌ Произошла ошибка при отправке профиля.")
            except Exception:
                pass
            break


# ========== Обработчики callback для быстрых действий ==========

@rate_limit()
@filter_old_messages
async def quick_actions_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик для быстрых действий (баланс, работа, казино, топ, тикеты)"""
    query = update.callback_query
    if not query:
        return
    
    try:
        await query.answer()
    except Exception as e:
        logger.error(f"Error answering callback query: {e}")
    
    callback_data = query.data
    
    try:
        if callback_data == "quick_balance":
            user_id = query.from_user.id
            economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
            balance = await economy_db.get_balance(user_id, force_refresh=True)
            
            keyboard = [
            [
                InlineKeyboardButton("💼 Работать", callback_data="quick_work"),
                InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
            ],
            [
                InlineKeyboardButton("📊 Топ игроков", callback_data="quick_top"),
                InlineKeyboardButton("💸 Перевести", callback_data="quick_pay_info"),
            ],
            [
                InlineKeyboardButton("🔄 Обновить", callback_data="quick_balance"),
            ],
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            try:
                await query.edit_message_text(
                    f"💰 <b>Ваш баланс</b>\n\n"
                    f"💵 <b>{balance:,}</b> монет\n\n"
                    f"💡 <b>Быстрые действия:</b>",
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    f"💰 <b>Ваш баланс</b>\n\n"
                    f"💵 <b>{balance:,}</b> монет\n\n"
                    f"💡 <b>Быстрые действия:</b>",
                    reply_markup=reply_markup,
                )
        
        elif callback_data == "quick_work":
            # Создаём временное сообщение для работы
            user_id = query.from_user.id
            economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
            
            now = int(datetime.now(timezone.utc).timestamp())
            last_work = await economy_db.get_last_work_time(user_id)
            
            if last_work and (now - last_work) < WORK_COOLDOWN:
                remaining = WORK_COOLDOWN - (now - last_work)
                minutes = remaining // 60
                seconds = remaining % 60
                
                keyboard = [
                [
                    InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
                    InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
                ],
                [
                        InlineKeyboardButton("🔄 Обновить", callback_data="quick_work"),
                ],
                ]
                reply_markup = InlineKeyboardMarkup(keyboard)
                
                try:
                    await query.edit_message_text(
                        f"⏰ <b>Работать можно только раз в 5 минут!</b>\n\n"
                        f"⏳ Осталось: <b>{minutes} мин. {seconds} сек.</b>",
                        reply_markup=reply_markup,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    await query.message.reply_html(
                        f"⏰ <b>Работать можно только раз в 5 минут!</b>\n\n"
                        f"⏳ Осталось: <b>{minutes} мин. {seconds} сек.</b>",
                        reply_markup=reply_markup,
                    )
                return
            
            # Выполняем работу
            job = random.choice(JOBS)
            earnings = random.randint(job["min"], job["max"])
            
            new_balance = await economy_db.add_balance(
                user_id, earnings, "work", f"Работа: {job['name']}"
            )
            await economy_db.set_last_work_time(user_id, now)
            
            keyboard = [
                [
                    InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
                    InlineKeyboardButton("🎰 Казино", callback_data="quick_casino_menu"),
                ],
                [
                    InlineKeyboardButton("📊 Топ игроков", callback_data="quick_top"),
                ],
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            try:
                await query.edit_message_text(
                    f"{job['emoji']} <b>Работа выполнена!</b>\n\n"
                    f"💼 Работа: <b>{job['name']}</b>\n"
                    f"💰 Заработано: <b>+{earnings:,}</b> монет\n"
                    f"💵 Новый баланс: <b>{new_balance:,}</b> монет\n\n"
                    f"⏰ Следующая работа через 5 минут",
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    f"{job['emoji']} <b>Работа выполнена!</b>\n\n"
                    f"💼 Работа: <b>{job['name']}</b>\n"
                    f"💰 Заработано: <b>+{earnings:,}</b> монет\n"
                    f"💵 Новый баланс: <b>{new_balance:,}</b> монет\n\n"
                    f"⏰ Следующая работа через 5 минут",
                    reply_markup=reply_markup,
                )
        
        elif callback_data == "quick_casino_menu":
            keyboard = [
                [
                    InlineKeyboardButton("🪙 Монетка (x2)", callback_data="casino_game_coin"),
                    InlineKeyboardButton("🎲 Кубик (x6)", callback_data="casino_game_dice"),
                ],
                [
                    InlineKeyboardButton("🎰 Слот (x10)", callback_data="casino_game_slot"),
                    InlineKeyboardButton("🎡 Рулетка (x36)", callback_data="casino_game_roulette"),
                ],
                [
                    InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
                ],
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            try:
                await query.edit_message_text(
                    "🎰 <b>Казино</b>\n\n"
                    "🎲 <b>Доступные игры:</b>\n"
                    "🪙 <b>Монетка</b> — подбросить монетку (x2)\n"
                    "🎲 <b>Кубик</b> — бросить кубик (x6)\n"
                    "🎰 <b>Слот-машина</b> — слот-машина (x10)\n"
                    "🎡 <b>Рулетка</b> — рулетка (x36)\n\n"
                    "💡 Минимальная ставка: <b>10</b> монет\n\n"
                    "🎯 <b>Выберите игру:</b>",
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    "🎰 <b>Казино</b>\n\n"
                    "🎲 <b>Доступные игры:</b>\n"
                    "🪙 <b>Монетка</b> — подбросить монетку (x2)\n"
                    "🎲 <b>Кубик</b> — бросить кубик (x6)\n"
                    "🎰 <b>Слот-машина</b> — слот-машина (x10)\n"
                    "🎡 <b>Рулетка</b> — рулетка (x36)\n\n"
                    "💡 Минимальная ставка: <b>10</b> монет\n\n"
                    "🎯 <b>Выберите игру:</b>",
                    reply_markup=reply_markup,
                )
        
        elif callback_data == "quick_top":
            economy_db: EconomyDatabase = context.application.bot_data["economy_db"]
            top_users = await economy_db.get_top_balance(limit=10)
            
            keyboard = [
                [
                    InlineKeyboardButton("💰 Мой баланс", callback_data="quick_balance"),
                    InlineKeyboardButton("🔄 Обновить", callback_data="quick_top"),
                ],
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            if not top_users:
                try:
                    await query.edit_message_text(
                        "📊 <b>Топ богачей</b>\n\n"
                        "📭 Пока никого нет в рейтинге.",
                        reply_markup=reply_markup,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    await query.message.reply_html(
                        "📊 <b>Топ богачей</b>\n\n"
                        "📭 Пока никого нет в рейтинге.",
                        reply_markup=reply_markup,
                    )
                return
            
            lines = []
            chat = query.message.chat
            medals = ["🥇", "🥈", "🥉", "4️⃣", "5️⃣", "6️⃣", "7️⃣", "8️⃣", "9️⃣", "🔟"]
            
            for idx, (user_id, balance) in enumerate(top_users):
                try:
                    target_user = await context.bot.get_chat_member(chat.id, user_id)
                    user_name = target_user.user.full_name
                    username = target_user.user.username
                except Exception:
                    user_name = f"ID {user_id}"
                    username = None
                
                medal = medals[idx] if idx < len(medals) else f"{idx + 1}."
                username_display = f"@{username}" if username else user_name
                lines.append(f"{medal} <b>{username_display}</b> — <b>{balance:,}</b> 💰")
            
            try:
                await query.edit_message_text(
                    "📊 <b>Топ богачей</b>\n\n" + "\n".join(lines),
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    "📊 <b>Топ богачей</b>\n\n" + "\n".join(lines),
                    reply_markup=reply_markup,
                )
        
        elif callback_data == "quick_mytickets":
            user_id = query.from_user.id
            db: ModerationDatabase = context.application.bot_data["db"]
            tickets = await db.get_user_tickets(user_id, None)
            
            keyboard = [
                [
                    InlineKeyboardButton("🔄 Обновить", callback_data="quick_mytickets"),
                ],
            ]
            reply_markup = InlineKeyboardMarkup(keyboard)
            
            if not tickets:
                try:
                    await query.edit_message_text(
                        "📭 <b>Ваши тикеты</b>\n\n"
                        "У вас пока нет тикетов.",
                        reply_markup=reply_markup,
                        parse_mode=ParseMode.HTML,
                    )
                except Exception:
                    await query.message.reply_html(
                        "📭 <b>Ваши тикеты</b>\n\n"
                        "У вас пока нет тикетов.",
                        reply_markup=reply_markup,
                    )
                return
            
            lines = []
            status_emoji = {"open": "🟢", "in_progress": "🟡", "closed": "🔴", "pending": "🟠"}
            ticket_buttons = []
            
            for ticket in tickets:
                status = ticket.get("status", "open")
                emoji = status_emoji.get(status, "⚪")
                ticket_id = ticket.get("id")
                lines.append(
                    f"{emoji} <b>#{ticket_id}</b> — {ticket['subject']}\n"
                    f"   📅 {ticket['created_at'][:16] if ticket.get('created_at') else 'N/A'}"
                )
                if len(ticket_buttons) < 5:
                    ticket_buttons.append(
                        InlineKeyboardButton(
                            f"#{ticket_id}",
                            callback_data=f"ticket_view_{ticket_id}"
                        )
                    )
            
            if ticket_buttons:
                ticket_keyboard = []
                for i in range(0, len(ticket_buttons), 2):
                    row = ticket_buttons[i:i+2]
                    ticket_keyboard.append(row)
                ticket_keyboard.append([InlineKeyboardButton("🔄 Обновить", callback_data="quick_mytickets")])
                reply_markup = InlineKeyboardMarkup(ticket_keyboard)
            
            try:
                await query.edit_message_text(
                    f"📋 <b>Ваши тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
                    f"💡 Нажмите на номер тикета для просмотра или используйте <code>/ticketreply [номер] [сообщение]</code>",
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    f"📋 <b>Ваши тикеты</b>\n\n" + "\n\n".join(lines) + "\n\n"
                    f"💡 Нажмите на номер тикета для просмотра или используйте <code>/ticketreply [номер] [сообщение]</code>",
                    reply_markup=reply_markup,
                )
        
        elif callback_data == "quick_pay_info":
            try:
                await query.edit_message_text(
                    "💸 <b>Перевод денег</b>\n\n"
                    "📝 <b>Использование:</b> <code>/pay @username &lt;сумма&gt;</code>\n\n"
                    "💡 <b>Пример:</b> <code>/pay @username 1000</code>\n\n"
                    "💡 Или ответьте на сообщение пользователя и напишите <code>/pay 1000</code>",
                    parse_mode=ParseMode.HTML,
                )
            except Exception:
                await query.message.reply_html(
                    "💸 <b>Перевод денег</b>\n\n"
                    "📝 <b>Использование:</b> <code>/pay @username &lt;сумма&gt;</code>\n\n"
                    "💡 <b>Пример:</b> <code>/pay @username 1000</code>\n\n"
                    "💡 Или ответьте на сообщение пользователя и напишите <code>/pay 1000</code>"
                )
        else:
            # Неизвестный callback
            logger.warning(f"Unknown quick action callback: {callback_data}")
            try:
                await query.answer("❌ Неизвестное действие", show_alert=True)
            except Exception:
                pass
    except Exception as e:
        logger.error(f"Error in quick_actions_callback: {e}", exc_info=True)
        try:
            await query.answer("❌ Произошла ошибка", show_alert=True)
        except Exception:
            pass


@rate_limit()
@filter_old_messages
async def casino_game_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик выбора игры в казино"""
    query = update.callback_query
    if not query:
        return
    
    await query.answer("💡 Укажите ставку командой: /casino [игра] [ставка]")
    
    game_map = {
        "casino_game_coin": "coin",
        "casino_game_dice": "dice",
        "casino_game_slot": "slot",
        "casino_game_roulette": "roulette",
    }
    
    game = game_map.get(query.data)
    if game:
        try:
            await query.edit_message_text(
                f"🎰 <b>Выбрана игра: {game}</b>\n\n"
                f"💡 Используйте команду:\n"
                f"<code>/casino {game} [ставка]</code>\n\n"
                f"💡 Пример: <code>/casino {game} 100</code>\n\n"
                f"💰 Минимальная ставка: <b>10</b> монет",
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            await query.message.reply_html(
                f"🎰 <b>Выбрана игра: {game}</b>\n\n"
                f"💡 Используйте команду:\n"
                f"<code>/casino {game} [ставка]</code>\n\n"
                f"💡 Пример: <code>/casino {game} 100</code>\n\n"
                f"💰 Минимальная ставка: <b>10</b> монет"
            )


@rate_limit()
@filter_old_messages
async def profile_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обработчик callback для профиля"""
    query = update.callback_query
    if not query:
        return
    
    try:
        await query.answer()
    except Exception:
        pass
    
    callback_data = query.data
    
    if callback_data.startswith("profile_refresh_"):
        target_id = int(callback_data.split("_")[-1])
        chat = query.message.chat
        user = query.from_user
        
        # Для личных сообщений используем chat_id = user_id
        chat_id = chat.id if chat.type != "private" else user.id
        
        db: ModerationDatabase = context.application.bot_data["db"]
        
        # Инициализируем статистику, если её нет
        stats = await db.get_user_stats(target_id, chat_id)
        if not stats:
            # Если статистики нет, инициализируем её
            await db.init_user_stats(target_id, chat_id)
            stats = await db.get_user_stats(target_id, chat_id)
        
        # Получаем информацию о пользователе
        try:
            if chat.type == "private":
                target_user = await context.bot.get_chat(target_id)
                target_name = target_user.first_name if hasattr(target_user, 'first_name') else f"ID {target_id}"
                username = target_user.username if hasattr(target_user, 'username') else None
            else:
                target_user = await context.bot.get_chat_member(chat.id, target_id)
                target_name = target_user.user.full_name
                username = target_user.user.username
        except Exception:
            target_name = f"ID {target_id}"
            username = None
        
        # Получаем уровень пользователя
        user_level = await get_user_level(target_id, chat_id, context)
        level_name = LEVEL_NAMES.get(user_level, f"Уровень {user_level}")
        
        # Получаем информацию о наказаниях
        punishments_info = await db.get_user_punishments(target_id, chat_id)
        
        # Получаем баланс
        economy_db: EconomyDatabase = context.application.bot_data.get("economy_db")
        balance = 0
        if economy_db:
            try:
                balance = await economy_db.get_balance(target_id)
            except Exception:
                pass
        
        username_text = f"@{username}" if username else f"<code>{target_id}</code>"
        
        # Формируем текст профиля
        if stats:
            first_seen = stats.get("first_seen", "Неизвестно")
            last_seen = stats.get("last_seen", "Неизвестно")
            message_count = stats.get("message_count", 0)
            warnings_count = stats.get("warnings_count", 0)
            mutes_count = stats.get("mutes_count", 0)
            bans_count = stats.get("bans_count", 0)
            
            # Форматируем даты
            try:
                if first_seen and first_seen != "Неизвестно" and str(first_seen) != "None":
                    if isinstance(first_seen, str):
                        first_seen_dt = datetime.fromisoformat(first_seen.replace("Z", "+00:00"))
                        first_seen = first_seen_dt.strftime("%d.%m.%Y %H:%M")
                    else:
                        first_seen = str(first_seen)
                else:
                    first_seen = "Неизвестно"
            except Exception:
                first_seen = "Неизвестно"
            
            try:
                if last_seen and last_seen != "Неизвестно" and str(last_seen) != "None":
                    if isinstance(last_seen, str):
                        last_seen_dt = datetime.fromisoformat(last_seen.replace("Z", "+00:00"))
                        last_seen = last_seen_dt.strftime("%d.%m.%Y %H:%M")
                    else:
                        last_seen = str(last_seen)
                else:
                    last_seen = "Неизвестно"
            except Exception:
                last_seen = "Неизвестно"
            
            profile_text = (
                f"👤 <b>Профиль пользователя</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Имя:</b> {target_name}\n"
                f"🆔 <b>ID:</b> {username_text}\n"
                f"📊 <b>Уровень:</b> {level_name}\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"📈 <b>Активность:</b>\n"
                f"📅 <b>Первый вход:</b> {first_seen}\n"
                f"🕐 <b>Последняя активность:</b> {last_seen}\n"
                f"💬 <b>Сообщений:</b> <b>{message_count:,}</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"⚠️ <b>Наказания:</b>\n"
                f"🔇 <b>Мутов:</b> {mutes_count}\n"
                f"🚫 <b>Банов:</b> {bans_count}\n"
                f"⚠️ <b>Предупреждений:</b> {warnings_count}\n"
            )
            
            if balance > 0:
                profile_text += f"\n━━━━━━━━━━━━━━━━━━━━\n"
                profile_text += f"💰 <b>Баланс:</b> <b>{balance:,}</b> монет\n"
            
            # Добавляем информацию о последних наказаниях (история)
            if punishments_info.get("punishments"):
                recent_punishments = punishments_info["punishments"][:5]  # Последние 5
                if recent_punishments:
                    profile_text += f"\n━━━━━━━━━━━━━━━━━━━━\n"
                    profile_text += f"📋 <b>История наказаний:</b>\n"
                    for pun in recent_punishments:
                        action_emoji = {
                            "mute": "🔇",
                            "ban": "🚫",
                            "unmute": "🔊",
                            "unban": "✅",
                            "warn": "⚠️",
                            "auto_ban_rejoin": "🔄"
                        }.get(pun.get("action", ""), "⚪")
                        action_name = {
                            "mute": "Мут",
                            "ban": "Бан",
                            "unmute": "Размут",
                            "unban": "Разбан",
                            "warn": "Предупреждение",
                            "auto_ban_rejoin": "Автобан (ре-джойн)"
                        }.get(pun.get("action", ""), pun.get("action", ""))
                        
                        created_at = pun.get("created_at", "")
                        if created_at:
                            try:
                                created_dt = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
                                created_at = created_dt.strftime("%d.%m.%Y %H:%M")
                            except Exception:
                                pass
                        
                        # Добавляем причину, если есть
                        metadata = pun.get("metadata", "")
                        reason = ""
                        if metadata:
                            try:
                                import json
                                meta_dict = json.loads(metadata) if isinstance(metadata, str) else metadata
                                reason = meta_dict.get("reason", "")
                                if reason and len(reason) > 30:
                                    reason = reason[:30] + "..."
                            except Exception:
                                pass
                        
                        if reason:
                            profile_text += f"{action_emoji} <b>{action_name}</b> — {created_at}\n   └ {reason}\n"
                        else:
                            profile_text += f"{action_emoji} <b>{action_name}</b> — {created_at}\n"
        else:
            profile_text = (
                f"👤 <b>Профиль пользователя</b>\n\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Имя:</b> {target_name}\n"
                f"🆔 <b>ID:</b> {username_text}\n"
                f"📊 <b>Уровень:</b> {level_name}\n\n"
                f"📭 <b>Статистика отсутствует</b>\n"
                f"Пользователь ещё не был активен в этом чате."
            )
        
        # Создаём кнопки
        keyboard = []
        if target_id == user.id:
            keyboard.append([
                InlineKeyboardButton("💰 Баланс", callback_data="quick_balance"),
                InlineKeyboardButton("📊 Топ", callback_data="quick_top"),
            ])
        else:
            if chat.type != "private":
                user_level = await get_user_level(user.id, chat.id, context)
                if user_level >= ADMIN_LEVEL_MODERATOR:
                    keyboard.append([
                        InlineKeyboardButton("🔇 Мут", callback_data=f"profile_mute_{target_id}"),
                        InlineKeyboardButton("🚫 Бан", callback_data=f"profile_ban_{target_id}"),
                    ])
        
        keyboard.append([
            InlineKeyboardButton("🔄 Обновить", callback_data=f"profile_refresh_{target_id}"),
        ])
        
        reply_markup = InlineKeyboardMarkup(keyboard) if keyboard else None
        
        # Отправляем сообщение с обработкой сетевых ошибок
        max_retries = 3
        for attempt in range(max_retries):
            try:
                await query.edit_message_text(
                    profile_text,
                    reply_markup=reply_markup,
                    parse_mode=ParseMode.HTML,
                )
                break
            except (NetworkError, TimedOut) as e:
                if attempt < max_retries - 1:
                    await asyncio.sleep(1 * (attempt + 1))
                    continue
                else:
                    logger.error(f"Не удалось обновить профиль после {max_retries} попыток: {e}")
                    try:
                        await query.message.reply_html(
                            profile_text,
                            reply_markup=reply_markup,
                        )
                    except Exception:
                        pass
                    break
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after)
                continue
            except BadRequest:
                # Сообщение не может быть отредактировано, отправляем новое
                try:
                    await query.message.reply_html(
                        profile_text,
                        reply_markup=reply_markup,
                    )
                    break
                except Exception as e:
                    logger.error(f"Ошибка при отправке профиля: {e}", exc_info=True)
                    break
            except Exception as e:
                logger.error(f"Ошибка при обновлении профиля: {e}", exc_info=True)
                try:
                    await query.message.reply_html(
                        profile_text,
                        reply_markup=reply_markup,
                    )
                except Exception:
                    pass
                break
    elif callback_data.startswith("profile_mute_") or callback_data.startswith("profile_ban_"):
        await query.answer("💡 Используйте команды /mute или /ban для наказания пользователя", show_alert=True)


def register_handlers(
    application: Application,
    settings: BotSettings,
    db: ModerationDatabase,
    economy_db: EconomyDatabase,
) -> None:
    application.bot_data["db"] = db
    application.bot_data["economy_db"] = economy_db
    application.bot_data["settings"] = settings
    application.superusers = set(settings.superuser_ids)
    
    # Проверяем, что все разделы help присутствуют
    required_help_sections = ["help_main", "help_moderation", "help_economy", "help_games", 
                              "help_utils", "help_tickets", "help_blacklist", "help_levels"]
    missing_sections = [s for s in required_help_sections if s not in HELP_TEXTS]
    if missing_sections:
        logger.warning(f"Missing help sections: {missing_sections}")
    else:
        logger.info(f"All help sections loaded: {list(HELP_TEXTS.keys())}")
    
    # Функция для обновления superusers в application
    async def update_superusers():
        db_superusers = await db.get_superusers()
        if db_superusers:
            application.superusers = set(db_superusers)
            settings.superuser_ids = tuple(sorted(db_superusers))
    
    application.bot_data["update_superusers"] = update_superusers

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CallbackQueryHandler(help_callback, pattern="^help_"))
    
    # Callback обработчики для кнопок
    application.add_handler(CallbackQueryHandler(antilink_toggle_callback, pattern="^antilink_toggle_"))
    application.add_handler(CallbackQueryHandler(unban_callback, pattern="^unban_user_"))
    application.add_handler(CallbackQueryHandler(unmute_callback, pattern="^unmute_user_"))
    
    # Callback обработчики для быстрых действий
    application.add_handler(CallbackQueryHandler(quick_actions_callback, pattern="^quick_"))
    application.add_handler(CallbackQueryHandler(casino_game_callback, pattern="^casino_game_"))
    application.add_handler(CallbackQueryHandler(profile_callback, pattern="^profile_"))
    application.add_handler(CommandHandler("ban", cmd_ban))
    application.add_handler(CommandHandler("unban", cmd_unban))
    application.add_handler(CommandHandler("mute", cmd_mute))
    application.add_handler(CommandHandler("unmute", cmd_unmute))
    application.add_handler(CommandHandler("blacklist", cmd_blacklist))
    application.add_handler(CommandHandler("banlist", cmd_banlist))
    application.add_handler(CommandHandler("mutelist", cmd_mutelist))
    application.add_handler(CommandHandler("setlevel", cmd_setlevel))
    application.add_handler(CommandHandler("level", cmd_level))
    application.add_handler(CommandHandler("levels", cmd_levels))
    
    # Экономика
    application.add_handler(CommandHandler("balance", cmd_balance))
    application.add_handler(CommandHandler("work", cmd_work))
    application.add_handler(CommandHandler("casino", cmd_casino))
    application.add_handler(CommandHandler("pay", cmd_pay))
    application.add_handler(CommandHandler("top", cmd_top))
    
    # Админские команды экономики
    application.add_handler(CommandHandler("give", cmd_give))
    application.add_handler(CommandHandler("setbalance", cmd_setbalance))
    
    # Тикеты поддержки
    application.add_handler(CommandHandler("ticket", cmd_ticket))
    application.add_handler(CommandHandler("newticket", cmd_ticket))
    application.add_handler(CommandHandler("mytickets", cmd_mytickets))
    application.add_handler(CommandHandler("ticketreply", cmd_ticketreply))
    application.add_handler(CommandHandler("tickets", cmd_tickets))
    application.add_handler(CommandHandler("ticketclose", cmd_ticketclose))
    application.add_handler(CommandHandler("ticketassign", cmd_ticketassign))
    
    # Управление superusers
    application.add_handler(CommandHandler("addsuperuser", cmd_addsuperuser))
    application.add_handler(CommandHandler("removesuperuser", cmd_removesuperuser))
    application.add_handler(CommandHandler("listsuperusers", cmd_listsuperusers))
    
    # Скрытые команды (только для суперпользователей)
    application.add_handler(CommandHandler("logger", cmd_logger))
    
    # Игра Мафия
    application.add_handler(CommandHandler("mafia", cmd_mafia))
    
    # Полезные команды
    application.add_handler(CommandHandler("quiz", cmd_quiz))
    application.add_handler(CallbackQueryHandler(quiz_callback, pattern="^quiz_answer_"))
    application.add_handler(CommandHandler("weather", cmd_weather))
    application.add_handler(CommandHandler("convert", cmd_convert))
    application.add_handler(CommandHandler("password", cmd_password))
    application.add_handler(CommandHandler("random", cmd_random))
    application.add_handler(CommandHandler("coin", cmd_coin))
    application.add_handler(CommandHandler("dice", cmd_dice))
    application.add_handler(CommandHandler("advice", cmd_advice))
    application.add_handler(CommandHandler("fact", cmd_fact))
    application.add_handler(CommandHandler("profile", cmd_profile))

    application.add_handler(ChatMemberHandler(watch_new_member, ChatMemberHandler.CHAT_MEMBER))

    application.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    
    # Обработчик для обновления статистики сообщений (для всех сообщений, включая команды)
    # Используем group=-1 чтобы он выполнялся первым, но не блокировал другие обработчики
    application.add_handler(MessageHandler(filters.ALL & ~filters.StatusUpdate.ALL, update_message_stats), group=-1)
    
    # Обработчик для удаления ссылок и пересылок (обрабатывает все сообщения кроме команд)
    application.add_handler(MessageHandler(~filters.COMMAND, check_and_delete_message))
    
    # Команда управления удалением ссылок
    application.add_handler(CommandHandler("antilink", cmd_antilink))


async def schedule_existing_mutes(application: Application) -> None:
    db: ModerationDatabase = application.bot_data["db"]
    job_queue = application.job_queue
    now_ts = int(datetime.now(timezone.utc).timestamp())

    for user_id, chat_id, until_ts in await db.get_mutes():
        if not until_ts:
            continue

        delay = max(0, until_ts - now_ts)
        job_queue.run_once(
            callback=unmute_job,
            when=delay,
            data={"user_id": user_id, "chat_id": chat_id},
            name=f"unmute:{chat_id}:{user_id}",
        )