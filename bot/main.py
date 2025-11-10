from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from telegram.ext import ApplicationBuilder

from .config import load_settings
from .database import ModerationDatabase
from .economy_db import EconomyDatabase
from .handlers import register_handlers, schedule_existing_mutes


logging.basicConfig(
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    level=logging.INFO,
)


def update_bot_status_file(status: str, settings) -> None:
    """
    Обновляет файл статуса бота.
    
    Args:
        status: "online" или "offline"
        settings: Настройки бота
    """
    try:
        # Используем директорию data для файла статуса
        status_file = settings.database_path.parent / "bot_status.json"
        status_file.parent.mkdir(parents=True, exist_ok=True)
        
        status_data = {
            "status": status,
            "timestamp": datetime.now().isoformat(),
            "is_running": status == "online",
        }
        
        with open(status_file, "w", encoding="utf-8") as f:
            json.dump(status_data, f, ensure_ascii=False, indent=2)
        
        logging.info(f"Статус бота обновлён: {status}")
    except Exception as e:
        logging.error(f"Ошибка при обновлении файла статуса: {e}", exc_info=True)


async def notify_bot_status(application, status: str, db: ModerationDatabase, settings) -> None:
    """
    Отправляет уведомления о статусе бота во все чаты и обновляет файл статуса.
    
    Args:
        application: Экземпляр Application
        status: "online" или "offline"
        db: База данных для получения списка чатов
        settings: Настройки бота
    """
    # Обновляем файл статуса
    update_bot_status_file(status, settings)
    
    try:
        bot = application.bot
        chat_ids = await db.get_all_chat_ids()
        
        if status == "online":
            message = (
                "🟢 <b>Бот готов к работе</b>\n\n"
                "✅ Бот включён и готов к использованию.\n"
                "💬 Все команды доступны."
            )
        else:  # offline
            message = (
                "🔴 <b>Бот выключен</b>\n\n"
                "⚠️ Бот временно недоступен.\n"
                "🔄 Бот будет перезапущен в ближайшее время."
            )
        
        # Отправляем сообщения во все чаты
        for chat_id in chat_ids:
            try:
                await bot.send_message(
                    chat_id=chat_id,
                    text=message,
                    parse_mode="HTML",
                )
            except Exception as e:
                # Игнорируем ошибки (бот удалён из чата, нет прав и т.д.)
                logging.debug(f"Не удалось отправить уведомление в чат {chat_id}: {e}")
        
        logging.info(f"Отправлено уведомлений о статусе '{status}' в {len(chat_ids)} чатов")
    except Exception as e:
        logging.error(f"Ошибка при отправке уведомлений о статусе: {e}", exc_info=True)


async def run_async() -> None:
    settings = load_settings()
    
    # Параллельная инициализация баз данных для ускорения
    db = ModerationDatabase(settings.database_path, pool_size=15)
    economy_db = EconomyDatabase(settings.economy_db_path, pool_size=15)
    
    # Инициализируем базы данных параллельно
    await asyncio.gather(
        db.init(),
        economy_db.init()
    )
    
    # Синхронизируем WAL файлы параллельно
    await asyncio.gather(
        db.sync_wal(),
        economy_db.sync_wal()
    )
    
    # Инвалидируем кэш параллельно
    await asyncio.gather(
        db.invalidate_cache(),
        economy_db.invalidate_cache()
    )
    
    # Инициализируем superusers в БД из .env, если их там нет
    db_superusers = await db.get_superusers()
    if not db_superusers and settings.superuser_ids:
        # Параллельное добавление superusers
        await asyncio.gather(*[
            db.add_superuser(user_id, added_by=None, notes="Initial from .env")
            for user_id in settings.superuser_ids
        ])
        db_superusers = list(settings.superuser_ids)
    
    # Загружаем superusers из БД (приоритет над .env)
    if db_superusers:
        settings.superuser_ids = tuple(sorted(db_superusers))

    application = (
        ApplicationBuilder()
        .token(settings.token)
        .concurrent_updates(True)
        .pool_timeout(60.0)  # Увеличено время ожидания пула
        .read_timeout(30.0)  # Таймаут чтения
        .write_timeout(30.0)  # Таймаут записи
        .connect_timeout(30.0)  # Таймаут подключения
        .build()
    )

    register_handlers(application, settings, db, economy_db)
    await schedule_existing_mutes(application)

    logging.info("Bot is coming online. Superusers: %s", settings.superuser_ids)
    
    # Устанавливаем статус "offline" перед запуском (на случай если бот был принудительно остановлен)
    update_bot_status_file("offline", settings)
    
    # Сохраняем время запуска для фильтрации старых сообщений
    bot_start_time = datetime.now().timestamp()
    application.bot_data["bot_start_time"] = bot_start_time
    
    await application.initialize()
    await application.start()
    await application.updater.start_polling(
        drop_pending_updates=True,  # Игнорируем старые обновления
        allowed_updates=None,  # Разрешаем все типы обновлений
    )
    
    # Отправляем уведомление о включении после полного запуска
    await notify_bot_status(application, "online", db, settings)

    try:
        await asyncio.Event().wait()
    finally:
        # Отправляем уведомление о выключении перед остановкой
        await notify_bot_status(application, "offline", db, settings)
        await application.updater.stop()
        await application.stop()
        await application.shutdown()
        await db.close()
        await economy_db.close()


def run() -> None:
    try:
        asyncio.run(run_async())
    except KeyboardInterrupt:
        logging.info("Shutdown requested by user.")


if __name__ == "__main__":
    run()






