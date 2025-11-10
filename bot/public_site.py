from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

logger = logging.getLogger(__name__)

# Инициализация приложения
app = FastAPI(title="Bot Public Site", version="1.0")

# Пути для шаблонов и статики
BASE_DIR = Path(__file__).parent.parent
templates_dir = BASE_DIR / "templates" / "public"
static_dir = BASE_DIR / "static"

# Создаём директории, если их нет
templates_dir.mkdir(parents=True, exist_ok=True)
static_dir.mkdir(exist_ok=True)

templates = Jinja2Templates(directory=str(templates_dir))
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


async def check_bot_status() -> dict:
    """
    Проверяет реальный статус бота через файл статуса.
    
    Returns:
        dict с ключами: status (bool), message (str), last_check (str)
    """
    try:
        # Путь к файлу статуса (в директории data)
        status_file = BASE_DIR / "data" / "bot_status.json"
        
        if not status_file.exists():
            return {
                "status": False,
                "message": "Бот не запущен",
                "last_check": datetime.now().isoformat(),
            }
        
        # Читаем файл статуса
        with open(status_file, "r", encoding="utf-8") as f:
            status_data = json.load(f)
        
        is_running = status_data.get("is_running", False)
        timestamp = status_data.get("timestamp", "")
        
        # Проверяем, не устарел ли статус (если файл не обновлялся более 5 минут, считаем бота неработающим)
        if timestamp:
            try:
                status_time = datetime.fromisoformat(timestamp)
                time_diff = (datetime.now() - status_time).total_seconds()
                # Если статус не обновлялся более 5 минут, считаем бота неработающим
                if time_diff > 300:  # 5 минут
                    is_running = False
            except Exception:
                pass
        
        if is_running:
            return {
                "status": True,
                "message": "Бот работает",
                "last_check": datetime.now().isoformat(),
                "timestamp": timestamp,
            }
        else:
            return {
                "status": False,
                "message": "Бот не запущен",
                "last_check": datetime.now().isoformat(),
                "timestamp": timestamp,
            }
    except json.JSONDecodeError:
        return {
            "status": False,
            "message": "Ошибка чтения статуса",
            "last_check": datetime.now().isoformat(),
        }
    except Exception as e:
        logger.error(f"Ошибка при проверке статуса бота: {e}")
        return {
            "status": False,
            "message": f"Ошибка: {str(e)[:50]}",
            "last_check": None,
        }


# Команды бота
COMMANDS = {
    "moderation": {
        "name": "Модерация",
        "icon": "fas fa-shield-alt",
        "commands": [
            {
                "command": "/ban",
                "description": "Забанить пользователя и добавить в чёрный список",
                "usage": "/ban [причина]",
                "example": "Ответьте на сообщение и напишите /ban Нарушение правил",
                "level": "⭐ Старший модератор",
            },
            {
                "command": "/unban",
                "description": "Разбанить пользователя и удалить из чёрного списка",
                "usage": "/unban @username",
                "example": "/unban @username",
                "level": "⭐ Старший модератор",
            },
            {
                "command": "/mute",
                "description": "Замьютить пользователя на указанное время",
                "usage": "/mute <минуты> [причина]",
                "example": "/mute @username 60 Нарушение правил",
                "level": "🛡️ Модератор",
            },
            {
                "command": "/unmute",
                "description": "Снять мут с пользователя",
                "usage": "/unmute @username",
                "example": "/unmute @username",
                "level": "🛡️ Модератор",
            },
            {
                "command": "/blacklist",
                "description": "Управление чёрным списком",
                "usage": "/blacklist [list|add|remove]",
                "example": "/blacklist list",
                "level": "👑 Администратор",
            },
        ],
    },
    "economy": {
        "name": "Экономика",
        "icon": "fas fa-coins",
        "commands": [
            {
                "command": "/balance",
                "description": "Показать ваш баланс",
                "usage": "/balance",
                "example": "/balance",
                "level": "👤 Все пользователи",
            },
            {
                "command": "/work",
                "description": "Работать для заработка денег",
                "usage": "/work",
                "example": "/work",
                "level": "👤 Все пользователи",
                "cooldown": "5 минут",
            },
            {
                "command": "/casino",
                "description": "Играть в казино (монетка, кубик, слот, рулетка)",
                "usage": "/casino <игра> <ставка> [число]",
                "example": "/casino coin 100",
                "level": "👤 Все пользователи",
            },
            {
                "command": "/pay",
                "description": "Перевести деньги другому пользователю",
                "usage": "/pay @username <сумма>",
                "example": "/pay @username 1000",
                "level": "👤 Все пользователи",
            },
            {
                "command": "/top",
                "description": "Показать топ-10 богатейших пользователей",
                "usage": "/top",
                "example": "/top",
                "level": "👤 Все пользователи",
            },
        ],
    },
    "admin": {
        "name": "Административные",
        "icon": "fas fa-user-shield",
        "commands": [
            {
                "command": "/setlevel",
                "description": "Установить уровень администратора",
                "usage": "/setlevel @username <уровень>",
                "example": "/setlevel @username 2",
                "level": "👑 Администратор",
            },
            {
                "command": "/level",
                "description": "Показать уровень пользователя",
                "usage": "/level [@username]",
                "example": "/level @username",
                "level": "🛡️ Модератор",
            },
            {
                "command": "/levels",
                "description": "Показать список всех администраторов",
                "usage": "/levels",
                "example": "/levels",
                "level": "🛡️ Модератор",
            },
            {
                "command": "/give",
                "description": "Выдать валюту пользователю",
                "usage": "/give @username <сумма>",
                "example": "/give @username 1000",
                "level": "👑 Администратор",
            },
            {
                "command": "/setbalance",
                "description": "Установить баланс пользователя",
                "usage": "/setbalance @username <сумма>",
                "example": "/setbalance @username 5000",
                "level": "🌟 Суперпользователь",
            },
        ],
    },
    "general": {
        "name": "Общие",
        "icon": "fas fa-info-circle",
        "commands": [
            {
                "command": "/start",
                "description": "Приветствие и информация о боте",
                "usage": "/start",
                "example": "/start",
                "level": "👤 Все пользователи",
            },
            {
                "command": "/help",
                "description": "Показать меню помощи с командами",
                "usage": "/help",
                "example": "/help",
                "level": "👤 Все пользователи",
            },
        ],
    },
}

# Уровни администраторов
ADMIN_LEVELS = [
    {"level": 0, "name": "👤 Пользователь", "description": "Обычный пользователь без специальных прав"},
    {"level": 1, "name": "🛡️ Модератор", "description": "Может мутить пользователей"},
    {"level": 2, "name": "⭐ Старший модератор", "description": "Может банить и мутить пользователей"},
    {"level": 3, "name": "👑 Администратор", "description": "Все права модерации, управление уровнями"},
    {"level": 4, "name": "🌟 Суперпользователь", "description": "Максимальные права, нельзя понизить"},
]


@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Главная страница."""
    bot_status = await check_bot_status()
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            "title": "Страж Чата — Telegram Модератор",
            "bot_status": bot_status,
        },
    )


@app.get("/commands", response_class=HTMLResponse)
async def commands(request: Request):
    """Страница с командами."""
    bot_status = await check_bot_status()
    return templates.TemplateResponse(
        "commands.html",
        {
            "request": request,
            "title": "Команды бота",
            "commands": COMMANDS,
            "admin_levels": ADMIN_LEVELS,
            "bot_status": bot_status,
        },
    )


@app.get("/about", response_class=HTMLResponse)
async def about(request: Request):
    """Страница о боте."""
    return templates.TemplateResponse(
        "about.html",
        {
            "request": request,
            "title": "О боте",
        },
    )


@app.get("/contact", response_class=HTMLResponse)
async def contact(request: Request):
    """Страница контактов."""
    return templates.TemplateResponse(
        "contact.html",
        {
            "request": request,
            "title": "Контакты",
        },
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)

