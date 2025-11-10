from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import platform
import secrets
import subprocess
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Annotated
from urllib.parse import parse_qs, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from .config import load_settings
from .database import ModerationDatabase
from .economy_db import EconomyDatabase
from .bot_api import BotAPI

logger = logging.getLogger(__name__)

# Инициализация приложения
app = FastAPI(title="Bot Admin Panel", version="2.0")

# Настройки
settings = load_settings()
db: ModerationDatabase | None = None
economy_db: EconomyDatabase | None = None
bot_api: BotAPI | None = None

# Кэш для dashboard (TTL 10 секунд)
_dashboard_cache: dict | None = None
_dashboard_cache_time: float = 0
_dashboard_cache_ttl = 10.0
_cache_lock = asyncio.Lock()

# Кэш для статистики администраторов (TTL 30 секунд)
_admins_stats_cache: list | None = None
_admins_stats_cache_time: float = 0
_admins_stats_cache_ttl = 30.0

# Пути для шаблонов и статики
BASE_DIR = Path(__file__).parent.parent
templates_dir = BASE_DIR / "templates"
static_dir = BASE_DIR / "static"
data_dir = BASE_DIR / "data"

# Создаём директории, если их нет
templates_dir.mkdir(exist_ok=True)
static_dir.mkdir(exist_ok=True)
data_dir.mkdir(exist_ok=True)

templates = Jinja2Templates(directory=str(templates_dir))
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# Генерируем секретный ключ для сессий (один раз при старте)
SESSION_SECRET_KEY = secrets.token_urlsafe(32)

# Настройка сессии: max_age в секундах (7 дней = 604800 секунд)
# ВАЖНО: SessionMiddleware должен быть добавлен ПОСЛЕДНИМ, чтобы выполниться ПЕРВЫМ
# В FastAPI/Starlette middleware выполняются в обратном порядке (LIFO)
# В Starlette SessionMiddleware: secret_key обязателен, max_age опционален
try:
    app.add_middleware(
        SessionMiddleware,
        secret_key=SESSION_SECRET_KEY,
        max_age=604800,  # 7 дней
    )
except TypeError:
    # Если max_age не поддерживается, используем только secret_key
    app.add_middleware(
        SessionMiddleware,
        secret_key=SESSION_SECRET_KEY,
    )

# Файл для хранения PID процесса бота
BOT_PID_FILE = data_dir / "bot_pid.txt"


# ========== Обработчики ошибок ==========

@app.exception_handler(status.HTTP_403_FORBIDDEN)
async def forbidden_handler(request: Request, exc: HTTPException):
    """Обработчик ошибки 403 - Доступ запрещён."""
    return templates.TemplateResponse(
        "error_403.html",
        {"request": request},
        status_code=403,
    )


@app.exception_handler(status.HTTP_404_NOT_FOUND)
async def not_found_handler(request: Request, exc: HTTPException):
    """Обработчик ошибки 404 - Страница не найдена."""
    return templates.TemplateResponse(
        "error_404.html",
        {"request": request},
        status_code=404,
    )


@app.exception_handler(status.HTTP_401_UNAUTHORIZED)
async def unauthorized_handler(request: Request, exc: HTTPException):
    """Обработчик ошибки 401 - Не авторизован."""
    return templates.TemplateResponse(
        "error_session.html",
        {"request": request},
        status_code=401,
    )


@app.exception_handler(status.HTTP_500_INTERNAL_SERVER_ERROR)
async def internal_server_error_handler(request: Request, exc: HTTPException):
    """Обработчик ошибки 500 - Внутренняя ошибка сервера."""
    error_detail = str(exc.detail) if exc.detail else None
    return templates.TemplateResponse(
        "error_500.html",
        {"request": request, "error_detail": error_detail},
        status_code=500,
    )


@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    """Обработчик всех необработанных исключений."""
    logger.error(f"Unhandled exception: {exc}", exc_info=True)
    error_detail = str(exc)
    return templates.TemplateResponse(
        "error_500.html",
        {"request": request, "error_detail": error_detail},
        status_code=500,
    )


# ========== Dependency Injection ==========

def get_database_sync() -> ModerationDatabase:
    """Синхронное получение экземпляра базы данных (для использования в startup)."""
    global db
    return db


def get_economy_database_sync() -> EconomyDatabase:
    """Синхронное получение экземпляра базы данных экономики (для использования в startup)."""
    global economy_db
    return economy_db


async def get_database() -> ModerationDatabase:
    """Dependency для получения экземпляра базы данных."""
    global db
    if db is None:
        # Если база не инициализирована, инициализируем (fallback)
        db = ModerationDatabase(settings.database_path, pool_size=10)
        await db.init()
    return db


async def get_economy_database() -> EconomyDatabase:
    """Dependency для получения экземпляра базы данных экономики."""
    global economy_db
    if economy_db is None:
        # Если база не инициализирована, инициализируем (fallback)
        economy_db = EconomyDatabase(settings.economy_db_path, pool_size=10)
        await economy_db.init()
    return economy_db


async def get_bot_api() -> BotAPI:
    """Dependency для получения экземпляра Bot API."""
    global bot_api
    if bot_api is None:
        bot_api = BotAPI(settings)
    return bot_api


async def get_bot_username() -> str:
    """Получает username бота из Bot API."""
    try:
        bot = BotAPI(settings)
        bot_instance = await bot.get_bot()
        bot_info = await bot_instance.get_me()
        return bot_info.username or ""
    except Exception as e:
        logger.error(f"Error getting bot username: {e}")
        return ""


def get_domain_from_request(request: Request) -> str | None:
    """Определяет домен из request для Telegram Login Widget."""
    domain = settings.web_panel_domain
    if not domain:
        # Автоматически определяем домен из request
        host = request.headers.get("host", "")
        if host:
            # Убираем порт, если это localhost
            if "localhost" in host or "127.0.0.1" in host:
                domain = None  # localhost не поддерживается Telegram Login Widget
            else:
                domain = host.split(":")[0]  # Убираем порт
        else:
            domain = None
    return domain


def verify_telegram_auth(data: dict, bot_token: str) -> bool:
    """
    Проверяет подпись данных от Telegram Login Widget.
    
    Args:
        data: Словарь с данными от Telegram (id, first_name, auth_date, hash, и т.д.)
        bot_token: Токен бота для проверки подписи
    
    Returns:
        True если подпись валидна, False иначе
    """
    try:
        # Извлекаем hash из данных
        received_hash = data.get("hash", None)
        if not received_hash:
            return False
        
        # Создаем копию данных без hash для проверки
        # ВАЖНО: Согласно документации Telegram, нужно включать только непустые поля
        # и сортировать их по алфавиту
        data_copy = {k: v for k, v in data.items() if k != "hash" and v}
        
        # Сортируем ключи по алфавиту и создаем строку для проверки
        # Формат: key=value\nkey2=value2 (сортировка по алфавиту)
        data_check_string = "\n".join(
            f"{key}={value}" for key, value in sorted(data_copy.items())
        )
        
        # Создаем секретный ключ из bot token
        secret_key = hashlib.sha256(bot_token.encode()).digest()
        
        # Вычисляем HMAC-SHA256
        calculated_hash = hmac.new(
            secret_key,
            data_check_string.encode(),
            hashlib.sha256
        ).hexdigest()
        
        # Сравниваем хеши
        return hmac.compare_digest(calculated_hash, received_hash)
    except Exception as e:
        logger.error(f"Error verifying Telegram auth: {e}")
        return False


# ========== Аутентификация ==========

def check_auth(user_id: int) -> bool:
    """Проверяет, является ли пользователь суперпользователем."""
    return user_id in settings.superuser_ids


async def get_current_user(request: Request) -> int | None:
    """Получает ID текущего пользователя из сессии."""
    # Проверяем, что SessionMiddleware установлен
    if not hasattr(request, "session"):
        logger.error("SessionMiddleware not installed! request.session not available")
        return None
    return request.session.get("user_id")


async def require_auth(request: Request) -> int:
    """Требует аутентификации, возвращает user_id."""
    # Проверяем, что SessionMiddleware установлен
    if not hasattr(request, "session"):
        logger.error("SessionMiddleware not installed! Cannot access request.session")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="SessionMiddleware must be installed to access request.session"
        )
    
    user_id = await get_current_user(request)
    if not user_id:
        # Сессия истекла или пользователь не авторизован
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired or not authenticated"
        )
    if not check_auth(user_id):
        # Пользователь не имеет прав доступа
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied"
        )
    return user_id


# ========== Middleware и обработка ошибок ==========

@app.middleware("http")
async def logging_middleware(request: Request, call_next):
    """Логирование запросов."""
    start_time = asyncio.get_event_loop().time()
    response = await call_next(request)
    process_time = asyncio.get_event_loop().time() - start_time
    logger.info(f"{request.method} {request.url.path} - {response.status_code} - {process_time:.3f}s")
    return response


async def handle_db_error(e: Exception, context: str) -> dict:
    """Унифицированная обработка ошибок базы данных."""
    error_trace = traceback.format_exc()
    logger.error(f"Database error in {context}: {e}\n{error_trace}")
    return {"success": False, "message": f"Ошибка базы данных: {str(e)}"}


# ========== Startup/Shutdown ==========

@app.on_event("startup")
async def startup():
    """Инициализация при запуске."""
    global db, economy_db, bot_api, _dashboard_cache, _dashboard_cache_time, _admins_stats_cache, _admins_stats_cache_time
    try:
        # Очищаем все кэши при старте для обновления данных
        async with _cache_lock:
            _dashboard_cache = None
            _dashboard_cache_time = 0
            _admins_stats_cache = None
            _admins_stats_cache_time = 0
        logger.info("Cache cleared on startup")
        
        # Инициализируем базы данных один раз при старте
        db = ModerationDatabase(settings.database_path, pool_size=10)
        await db.init()
        # Синхронизируем WAL файлы для применения всех изменений
        await db.sync_wal()
        # Инвалидируем кэш базы данных при старте
        await db.invalidate_cache()
        logger.info("Moderation database initialized, WAL synced and cache invalidated")
        
        economy_db = EconomyDatabase(settings.economy_db_path, pool_size=10)
        await economy_db.init()
        # Синхронизируем WAL файлы для применения всех изменений
        await economy_db.sync_wal()
        # Инвалидируем кэш базы данных при старте
        await economy_db.invalidate_cache()
        logger.info("Economy database initialized, WAL synced and cache invalidated")
        
        # Инициализируем Bot API
        bot_api = BotAPI(settings)
        logger.info("Bot API initialized")
        
        logger.info("Web panel started successfully")
    except Exception as e:
        logger.error(f"Failed to initialize web panel: {e}", exc_info=True)
        raise


@app.on_event("shutdown")
async def shutdown():
    """Закрытие соединений при остановке."""
    global db, economy_db, bot_api
    if db:
        try:
            await db.close()
            logger.info("Database connections closed")
        except Exception as e:
            logger.error(f"Error closing database: {e}", exc_info=True)
    if economy_db:
        try:
            await economy_db.close()
            logger.info("Economy database connections closed")
        except Exception as e:
            logger.error(f"Error closing economy database: {e}", exc_info=True)
    if bot_api:
        try:
            await bot_api.close()
            logger.info("Bot API closed")
        except Exception as e:
            logger.error(f"Error closing bot API: {e}", exc_info=True)


# ========== Роуты ==========

@app.get("/", response_class=HTMLResponse)
async def index(request: Request):
    """Главная страница - редирект на логин или дашборд."""
    user_id = await get_current_user(request)
    if user_id and check_auth(user_id):
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    
    # Получаем bot username и домен для Telegram Login Widget
    bot_username = await get_bot_username()
    domain = get_domain_from_request(request)
    
    return templates.TemplateResponse(
        "login.html",
        {
            "request": request,
            "bot_username": bot_username,
            "domain": domain,
        }
    )


@app.post("/login")
async def login(
    request: Request,
    user_id: int = Form(...),
):
    """Вход в систему."""
    # Получаем bot username и домен для шаблона
    bot_username = await get_bot_username()
    domain = get_domain_from_request(request)
    
    # Проверяем, что SessionMiddleware установлен
    if not hasattr(request, "session"):
        logger.error("SessionMiddleware not installed! Cannot access request.session in login")
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Ошибка конфигурации сервера. Обратитесь к администратору.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    if not check_auth(user_id):
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Доступ запрещён. Вы не являетесь суперпользователем.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    # Устанавливаем сессию с явным обновлением
    request.session["user_id"] = user_id
    request.session["login_time"] = time.time()  # Время входа для отслеживания
    
    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return response


@app.get("/auth/telegram")
async def auth_telegram(
    request: Request,
    id: int = Query(...),
    first_name: str = Query(""),
    last_name: str = Query(""),
    username: str = Query(""),
    photo_url: str = Query(""),
    auth_date: int = Query(...),
    hash: str = Query(...),
):
    """Обработка callback от Telegram Login Widget."""
    # Получаем bot username и домен для шаблона
    bot_username = await get_bot_username()
    domain = get_domain_from_request(request)
    
    # Проверяем, что SessionMiddleware установлен
    if not hasattr(request, "session"):
        logger.error("SessionMiddleware not installed! Cannot access request.session in auth_telegram")
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Ошибка конфигурации сервера. Обратитесь к администратору.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    # Проверяем, что данные не устарели (не более 24 часов)
    current_time = int(time.time())
    if current_time - auth_date > 86400:  # 24 часа
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Данные авторизации устарели. Попробуйте войти снова.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    # Собираем данные для проверки подписи
    auth_data = {
        "id": id,
        "first_name": first_name,
        "last_name": last_name,
        "username": username,
        "photo_url": photo_url,
        "auth_date": auth_date,
        "hash": hash,
    }
    
    # Проверяем подпись
    if not verify_telegram_auth(auth_data, settings.token):
        logger.warning(f"Invalid Telegram auth signature for user {id}")
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Неверная подпись данных. Попробуйте войти снова.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    # Проверяем, является ли пользователь суперпользователем
    if not check_auth(id):
        logger.warning(f"User {id} tried to login but is not a superuser")
        return templates.TemplateResponse(
            "login.html",
            {
                "request": request,
                "error": "Доступ запрещён. Вы не являетесь суперпользователем.",
                "bot_username": bot_username,
                "domain": domain,
            },
        )
    
    # Устанавливаем сессию
    request.session["user_id"] = id
    request.session["login_time"] = time.time()
    request.session["telegram_username"] = username
    request.session["telegram_first_name"] = first_name
    
    logger.info(f"User {id} ({username or first_name}) logged in via Telegram")
    
    response = RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return response


@app.get("/logout")
async def logout(request: Request):
    """Выход из системы."""
    if hasattr(request, "session"):
        request.session.clear()
    return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)


@app.get("/dashboard", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """Главная панель управления с кэшированием."""
    global _dashboard_cache, _dashboard_cache_time
    
    # Проверяем кэш
    current_time = asyncio.get_event_loop().time()
    async with _cache_lock:
        if _dashboard_cache and (current_time - _dashboard_cache_time) < _dashboard_cache_ttl:
            stats = _dashboard_cache
            return templates.TemplateResponse(
                "dashboard.html",
                {
                    "request": request,
                    "user_id": user_id,
                    "stats": stats,
                },
            )
    
    try:
        # Параллельные запросы для ускорения (только необходимые данные)
        error_logs_task = database.get_error_logs(limit=5)
        audit_logs_task = database.get_audit_log(limit=5)
        blacklist_task = database.list_blacklist()
        mutes_task = database.get_mutes()
        transactions_task = economy_database.get_transactions(limit=5)
        top_users_task = economy_database.get_top_balance(limit=5)
        
        # Ждём все запросы параллельно с таймаутом
        try:
            error_logs, audit_logs, blacklist, mutes, transactions, top_users = await asyncio.wait_for(
                asyncio.gather(
                    error_logs_task,
                    audit_logs_task,
                    blacklist_task,
                    mutes_task,
                    transactions_task,
                    top_users_task,
                    return_exceptions=True,
                ),
                timeout=5.0,  # Таймаут 5 секунд
            )
        except asyncio.TimeoutError:
            logger.warning("Dashboard queries timeout, using cached or default values")
            error_logs, audit_logs, blacklist, mutes, transactions, top_users = [], [], [], [], [], []
        
        # Обрабатываем исключения
        if isinstance(error_logs, Exception):
            logger.error(f"Error fetching error logs: {error_logs}")
            error_logs = []
        if isinstance(audit_logs, Exception):
            logger.error(f"Error fetching audit logs: {audit_logs}")
            audit_logs = []
        if isinstance(blacklist, Exception):
            logger.error(f"Error fetching blacklist: {blacklist}")
            blacklist = []
        if isinstance(mutes, Exception):
            logger.error(f"Error fetching mutes: {mutes}")
            mutes = []
        if isinstance(transactions, Exception):
            logger.error(f"Error fetching transactions: {transactions}")
            transactions = []
        if isinstance(top_users, Exception):
            logger.error(f"Error fetching top users: {top_users}")
            top_users = []
        
        # Подсчитываем общую сумму транзакций
        total_transactions = 0
        if isinstance(transactions, list):
            total_transactions = sum(t.get("amount", 0) for t in transactions)
        
        stats = {
            "recent_errors": len(error_logs) if isinstance(error_logs, list) else 0,
            "recent_actions": len(audit_logs) if isinstance(audit_logs, list) else 0,
            "blacklist_count": len(blacklist) if isinstance(blacklist, list) else 0,
            "active_mutes": len(mutes) if isinstance(mutes, list) else 0,
            "recent_transactions": len(transactions) if isinstance(transactions, list) else 0,
            "total_transactions_amount": total_transactions,
            "top_users": top_users if isinstance(top_users, list) else [],
        }
        
        # Обновляем кэш
        async with _cache_lock:
            _dashboard_cache = stats
            _dashboard_cache_time = current_time
        
        return templates.TemplateResponse(
            "dashboard.html",
            {
                "request": request,
                "user_id": user_id,
                "stats": stats,
            },
        )
    except Exception as e:
        logger.error(f"Error in dashboard: {e}", exc_info=True)
        # Используем кэш при ошибке, если есть
        async with _cache_lock:
            if _dashboard_cache:
                stats = _dashboard_cache
            else:
                stats = {
                    "recent_errors": 0,
                    "recent_actions": 0,
                    "blacklist_count": 0,
                    "active_mutes": 0,
                    "recent_transactions": 0,
                    "total_transactions_amount": 0,
                    "top_users": [],
                }
        
        return templates.TemplateResponse(
            "dashboard.html",
            {
                "request": request,
                "user_id": user_id,
                "stats": stats,
                "error": f"Ошибка при загрузке данных: {str(e)}",
            },
        )


@app.get("/logs/errors", response_class=HTMLResponse)
async def logs_errors(
    request: Request,
    limit: int = 50,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Страница логов ошибок."""
    try:
        error_logs = await database.get_error_logs(limit=min(limit, 500))
        return templates.TemplateResponse(
            "logs_errors.html",
            {
                "request": request,
                "user_id": user_id,
                "logs": error_logs,
                "limit": limit,
            },
        )
    except Exception as e:
        logger.error(f"Error in logs_errors: {e}", exc_info=True)
        return templates.TemplateResponse(
            "logs_errors.html",
            {
                "request": request,
                "user_id": user_id,
                "logs": [],
                "limit": limit,
                "error": f"Ошибка при загрузке логов: {str(e)}",
            },
        )


@app.get("/logs/error/{error_id}", response_class=HTMLResponse)
async def log_error_detail(
    request: Request,
    error_id: int,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Детальная информация об ошибке."""
    try:
        error_data = await database.get_error_by_id(error_id)
        if not error_data:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Error not found")
        
        return templates.TemplateResponse(
            "error_detail.html",
            {
                "request": request,
                "user_id": user_id,
                "error": error_data,
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in log_error_detail: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Ошибка при загрузке данных: {str(e)}",
        )


@app.get("/logs/audit", response_class=HTMLResponse)
async def logs_audit(
    request: Request,
    limit: int = 50,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Страница логов действий модерации."""
    try:
        audit_logs = await database.get_audit_log(limit=min(limit, 500))
        return templates.TemplateResponse(
            "logs_audit.html",
            {
                "request": request,
                "user_id": user_id,
                "logs": audit_logs,
                "limit": limit,
            },
        )
    except Exception as e:
        logger.error(f"Error in logs_audit: {e}", exc_info=True)
        return templates.TemplateResponse(
            "logs_audit.html",
            {
                "request": request,
                "user_id": user_id,
                "logs": [],
                "limit": limit,
                "error": f"Ошибка при загрузке логов: {str(e)}",
            },
        )


@app.get("/manage/blacklist", response_class=HTMLResponse)
async def manage_blacklist(
    request: Request,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Управление чёрным списком."""
    try:
        blacklist = await database.list_blacklist()
        return templates.TemplateResponse(
            "manage_blacklist.html",
            {
                "request": request,
                "user_id": user_id,
                "blacklist": blacklist,
            },
        )
    except Exception as e:
        logger.error(f"Error in manage_blacklist: {e}", exc_info=True)
        return templates.TemplateResponse(
            "manage_blacklist.html",
            {
                "request": request,
                "user_id": user_id,
                "blacklist": [],
                "error": f"Ошибка при загрузке чёрного списка: {str(e)}",
            },
        )


@app.post("/api/blacklist/add")
async def api_blacklist_add(
    request: Request,
    user_id: int = Form(...),
    reason: str = Form(""),
    current_user: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Добавить пользователя в чёрный список."""
    try:
        await database.add_to_blacklist(user_id, reason)
        await database.log_action(
            "blacklist_add",
            user_id,
            current_user,
            f"Добавлен в чёрный список через веб-панель: {reason}",
        )
        return JSONResponse({"success": True, "message": f"User {user_id} added to blacklist"})
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_blacklist_add"), status_code=500)


@app.post("/api/blacklist/remove")
async def api_blacklist_remove(
    request: Request,
    user_id: int = Form(...),
    current_user: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Удалить пользователя из чёрного списка."""
    try:
        await database.remove_from_blacklist(user_id)
        await database.log_action(
            "blacklist_remove",
            user_id,
            current_user,
            "Удалён из чёрного списка через веб-панель",
        )
        return JSONResponse({"success": True, "message": f"User {user_id} removed from blacklist"})
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_blacklist_remove"), status_code=500)


@app.get("/manage/mutes", response_class=HTMLResponse)
async def manage_mutes(
    request: Request,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Управление мутами."""
    try:
        mutes = await database.get_mutes()
        mutes_data = [
            {
                "user_id": user_id_mute,
                "chat_id": chat_id,
                "until_timestamp": until_timestamp,
                "is_permanent": until_timestamp is None,
            }
            for user_id_mute, chat_id, until_timestamp in mutes
        ]
        
        return templates.TemplateResponse(
            "manage_mutes.html",
            {
                "request": request,
                "user_id": user_id,
                "mutes": mutes_data,
            },
        )
    except Exception as e:
        logger.error(f"Error in manage_mutes: {e}", exc_info=True)
        return templates.TemplateResponse(
            "manage_mutes.html",
            {
                "request": request,
                "user_id": user_id,
                "mutes": [],
                "error": f"Ошибка при загрузке мутов: {str(e)}",
            },
        )


# ========== ЭКОНОМИКА ==========

@app.get("/economy/balances", response_class=HTMLResponse)
async def economy_balances(
    request: Request,
    limit: int = 50,
    user_id: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """Управление балансами пользователей."""
    try:
        top_users = await economy_database.get_top_balance(limit=min(limit, 100))
        balances = [{"user_id": uid, "balance": balance} for uid, balance in top_users]
        
        return templates.TemplateResponse(
            "economy_balances.html",
            {
                "request": request,
                "user_id": user_id,
                "balances": balances,
                "limit": limit,
            },
        )
    except Exception as e:
        logger.error(f"Error in economy_balances: {e}", exc_info=True)
        return templates.TemplateResponse(
            "economy_balances.html",
            {
                "request": request,
                "user_id": user_id,
                "balances": [],
                "limit": limit,
                "error": f"Ошибка при загрузке балансов: {str(e)}",
            },
            status_code=500,
        )


@app.get("/economy/transactions", response_class=HTMLResponse)
async def economy_transactions(
    request: Request,
    limit: int = 50,
    current_user: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """Страница логов транзакций."""
    # Получаем параметр из query string
    user_id_filter_param = request.query_params.get("user_id_filter")
    user_id_filter = None
    if user_id_filter_param:
        try:
            user_id_filter = int(user_id_filter_param)
        except ValueError:
            user_id_filter = None
    
    try:
        transactions = await economy_database.get_transactions(
            user_id=user_id_filter, limit=min(limit, 500)
        )
        return templates.TemplateResponse(
            "economy_transactions.html",
            {
                "request": request,
                "user_id": current_user,
                "transactions": transactions,
                "limit": limit,
                "user_id_filter": user_id_filter,
            },
        )
    except Exception as e:
        logger.error(f"Error in economy_transactions: {e}", exc_info=True)
        return templates.TemplateResponse(
            "economy_transactions.html",
            {
                "request": request,
                "user_id": current_user,
                "transactions": [],
                "limit": limit,
                "user_id_filter": user_id_filter,
                "error": f"Ошибка при загрузке транзакций: {str(e)}",
            },
        )


@app.get("/manage/admins", response_class=HTMLResponse)
async def manage_admins(
    request: Request,
    chat_id: int = 0,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Управление уровнями администраторов."""
    try:
        if chat_id:
            admins_raw = await database.get_all_admins(chat_id)
            admins = [(uid, level, chat_id) for uid, level in admins_raw]
        else:
            admins = []
            chat_ids = await database.get_all_chat_ids()
            # Ограничиваем для производительности
            for cid in chat_ids[:10]:
                chat_admins = await database.get_all_admins(cid)
                admins.extend([(uid, level, cid) for uid, level in chat_admins])
        
        return templates.TemplateResponse(
            "manage_admins.html",
            {
                "request": request,
                "user_id": user_id,
                "admins": admins,
                "chat_id": chat_id,
            },
        )
    except Exception as e:
        logger.error(f"Error in manage_admins: {e}", exc_info=True)
        return templates.TemplateResponse(
            "manage_admins.html",
            {
                "request": request,
                "user_id": user_id,
                "admins": [],
                "chat_id": chat_id,
                "error": f"Ошибка при загрузке администраторов: {str(e)}",
            },
        )


# ========== API Endpoints ==========

@app.post("/api/admin/setlevel")
async def api_admin_setlevel(
    request: Request,
    user_id: int = Form(...),
    chat_id: int = Form(...),
    level: int = Form(...),
    current_user: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Установить уровень администратора."""
    try:
        # Валидация уровня
        if level < 0 or level > 4:
            return JSONResponse(
                {"success": False, "message": "Уровень должен быть от 0 до 4"},
                status_code=400,
            )
        
        # Валидация user_id и chat_id
        if not user_id or user_id <= 0:
            return JSONResponse(
                {"success": False, "message": "Некорректный User ID"},
                status_code=400,
            )
        
        if not chat_id:
            return JSONResponse(
                {"success": False, "message": "Некорректный Chat ID"},
                status_code=400,
            )
        
        # Устанавливаем уровень
        await database.set_admin_level(user_id, chat_id, level)
        
        # Логируем действие
        await database.log_action(
            "set_level",
            user_id,
            current_user,
            f"Установлен уровень {level} через веб-панель для чата {chat_id}",
        )
        
        level_names = {
            0: "👤 Пользователь",
            1: "🛡️ Модератор",
            2: "⭐ Старший модератор",
            3: "👑 Администратор",
            4: "🌟 Суперпользователь",
        }
        
        return JSONResponse({
            "success": True,
            "message": f"Уровень {level} ({level_names.get(level, 'Неизвестно')}) установлен для пользователя {user_id} в чате {chat_id}"
        })
    except Exception as e:
        logger.error(f"Error in api_admin_setlevel: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_admin_setlevel"), status_code=500)


@app.post("/api/admin/removelevel")
async def api_admin_removelevel(
    request: Request,
    user_id: int = Form(...),
    chat_id: int = Form(...),
    current_user: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Удалить уровень администратора."""
    try:
        await database.remove_admin_level(user_id, chat_id)
        await database.log_action(
            "remove_level",
            user_id,
            current_user,
            "Уровень удалён через веб-панель",
        )
        return JSONResponse({"success": True, "message": f"Уровень удалён для пользователя {user_id}"})
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_admin_removelevel"), status_code=500)


# ========== API ЭКОНОМИКИ ==========

@app.get("/api/economy/balance/{user_id}")
async def api_get_balance(
    user_id: int,
    current_user: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """API: Получить баланс пользователя."""
    try:
        balance = await economy_database.get_balance(user_id)
        stats = await economy_database.get_user_stats(user_id)
        return JSONResponse({"success": True, "balance": balance, "stats": stats})
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_get_balance"), status_code=500)


@app.post("/api/economy/give")
async def api_economy_give(
    request: Request,
    user_id: int = Form(...),
    amount: int = Form(...),
    description: str = Form(""),
    current_user: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Выдать валюту пользователю."""
    try:
        if amount < 1:
            return JSONResponse(
                {"success": False, "message": "Сумма должна быть положительной"},
                status_code=400,
            )
        
        new_balance = await economy_database.add_balance(
            user_id,
            amount,
            "admin_give",
            description or f"Выдано администратором {current_user} через веб-панель",
        )
        
        # Инвалидируем кэш для этого пользователя, чтобы изменения были видны сразу
        await economy_database.invalidate_cache(user_id)
        
        # Логируем действие
        await database.log_action(
            "give_currency",
            user_id,
            current_user,
            f"Выдано {amount} монет через веб-панель",
        )
        
        return JSONResponse({
            "success": True,
            "message": f"Выдано {amount:,} монет пользователю {user_id}",
            "new_balance": new_balance,
        })
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_economy_give"), status_code=500)


@app.post("/api/economy/set")
async def api_economy_set(
    request: Request,
    user_id: int = Form(...),
    balance: int = Form(...),
    description: str = Form(""),
    current_user: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Установить баланс пользователя."""
    try:
        if balance < 0:
            return JSONResponse(
                {"success": False, "message": "Баланс не может быть отрицательным"},
                status_code=400,
            )
        
        # Устанавливаем баланс
        await economy_database.set_balance(
            user_id,
            balance,
            "admin_set",
            description or f"Баланс установлен администратором {current_user} через веб-панель",
        )
        
        # Инвалидируем кэш для этого пользователя, чтобы изменения были видны сразу
        await economy_database.invalidate_cache(user_id)
        
        # Логируем действие
        await database.log_action(
            "set_balance",
            user_id,
            current_user,
            f"Баланс установлен на {balance} через веб-панель",
        )
        
        return JSONResponse({
            "success": True,
            "message": f"Баланс установлен: {balance:,}",
        })
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_economy_set"), status_code=500)


@app.get("/api/economy/transactions")
async def api_economy_transactions(
    user_id_filter: int | None = None,
    limit: int = 50,
    current_user: int = Depends(require_auth),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """API: Получить транзакции."""
    try:
        transactions = await economy_database.get_transactions(
            user_id=user_id_filter, limit=min(limit, 500)
        )
        return JSONResponse({"success": True, "transactions": transactions})
    except Exception as e:
        return JSONResponse(await handle_db_error(e, "api_economy_transactions"), status_code=500)


# ========== API УПРАВЛЕНИЯ БОТОМ ==========

@app.post("/api/bot/ban")
async def api_bot_ban(
    chat_id: int = Form(...),
    user_id: int = Form(...),
    reason: str = Form(""),
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Забанить пользователя."""
    try:
        # Выполняем бан через Bot API
        result = await bot_api_instance.ban_user(chat_id=chat_id, user_id=user_id)
        
        if result["success"]:
            # Добавляем в чёрный список
            await database.add_to_blacklist(user_id, reason or "Бан через веб-панель")
            # Логируем действие
            await database.log_action("ban", user_id, current_user, reason or "Бан через веб-панель")
            return JSONResponse({"success": True, "message": result["message"]})
        else:
            return JSONResponse({"success": False, "message": result["message"]}, status_code=400)
    except Exception as e:
        logger.error(f"Error in api_bot_ban: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_ban"), status_code=500)


@app.post("/api/bot/unban")
async def api_bot_unban(
    chat_id: int = Form(...),
    user_id: int = Form(...),
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Разбанить пользователя."""
    try:
        # Выполняем разбан через Bot API
        result = await bot_api_instance.unban_user(chat_id=chat_id, user_id=user_id)
        
        if result["success"]:
            # Удаляем из чёрного списка
            await database.remove_from_blacklist(user_id)
            # Логируем действие
            await database.log_action("unban", user_id, current_user, "Разбан через веб-панель")
            return JSONResponse({"success": True, "message": result["message"]})
        else:
            return JSONResponse({"success": False, "message": result["message"]}, status_code=400)
    except Exception as e:
        logger.error(f"Error in api_bot_unban: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_unban"), status_code=500)


@app.post("/api/bot/mute")
async def api_bot_mute(
    chat_id: int = Form(...),
    user_id: int = Form(...),
    minutes: int = Form(0),  # 0 = бессрочный мут
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Замутить пользователя."""
    try:
        from datetime import datetime, timezone, timedelta
        
        # Вычисляем until_date
        until_date = None
        if minutes > 0:
            until_date = int((datetime.now(timezone.utc) + timedelta(minutes=minutes)).timestamp())
        
        # Выполняем мут через Bot API
        result = await bot_api_instance.mute_user(chat_id=chat_id, user_id=user_id, until_date=until_date)
        
        if result["success"]:
            # Сохраняем мут в базу данных
            if until_date:
                await database.add_mute(user_id, chat_id, until_date)
            else:
                await database.add_mute(user_id, chat_id, None)
            # Логируем действие
            duration_text = f"{minutes} минут" if minutes > 0 else "бессрочно"
            await database.log_action("mute", user_id, current_user, f"Мут на {duration_text} через веб-панель")
            return JSONResponse({"success": True, "message": result["message"]})
        else:
            return JSONResponse({"success": False, "message": result["message"]}, status_code=400)
    except Exception as e:
        logger.error(f"Error in api_bot_mute: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_mute"), status_code=500)


@app.post("/api/bot/unmute")
async def api_bot_unmute(
    chat_id: int = Form(...),
    user_id: int = Form(...),
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Размутить пользователя."""
    try:
        # Выполняем размут через Bot API
        result = await bot_api_instance.unmute_user(chat_id=chat_id, user_id=user_id)
        
        if result["success"]:
            # Удаляем мут из базы данных
            await database.remove_mute(user_id, chat_id)
            # Логируем действие
            await database.log_action("unmute", user_id, current_user, "Размут через веб-панель")
            return JSONResponse({"success": True, "message": result["message"]})
        else:
            return JSONResponse({"success": False, "message": result["message"]}, status_code=400)
    except Exception as e:
        logger.error(f"Error in api_bot_unmute: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_unmute"), status_code=500)


@app.post("/api/bot/send_message")
async def api_bot_send_message(
    chat_id: int = Form(...),
    text: str = Form(...),
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Отправить сообщение от имени бота."""
    try:
        # Отправляем сообщение через Bot API
        result = await bot_api_instance.send_message(chat_id=chat_id, text=text)
        
        if result["success"]:
            # Логируем действие
            await database.log_action(
                "send_message",
                0,  # target_user_id = 0 для системных действий
                current_user,
                f"Отправлено сообщение в чат {chat_id}",
            )
            return JSONResponse({"success": True, "message": result["message"], "message_id": result.get("message_id")})
        else:
            return JSONResponse({"success": False, "message": result["message"]}, status_code=400)
    except Exception as e:
        logger.error(f"Error in api_bot_send_message: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_send_message"), status_code=500)


@app.get("/api/bot/chat_member/{chat_id}/{user_id}")
async def api_bot_get_chat_member(
    chat_id: int,
    user_id: int,
    current_user: int = Depends(require_auth),
    bot_api_instance: BotAPI = Depends(get_bot_api),
):
    """API: Получить информацию о пользователе в чате."""
    try:
        result = await bot_api_instance.get_chat_member(chat_id=chat_id, user_id=user_id)
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Error in api_bot_get_chat_member: {e}", exc_info=True)
        return JSONResponse(await handle_db_error(e, "api_bot_get_chat_member"), status_code=500)


def get_bot_status_from_file() -> dict:
    """Получает статус бота из файла."""
    try:
        status_file = data_dir / "bot_status.json"
        if not status_file.exists():
            return {
                "is_running": False,
                "status": "offline",
                "message": "Бот не запущен",
            }
        
        with open(status_file, "r", encoding="utf-8") as f:
            status_data = json.load(f)
        
        is_running = status_data.get("is_running", False)
        timestamp = status_data.get("timestamp", "")
        
        # Проверяем, не устарел ли статус
        if timestamp:
            try:
                status_time = datetime.fromisoformat(timestamp)
                time_diff = (datetime.now() - status_time).total_seconds()
                if time_diff > 300:  # 5 минут
                    is_running = False
            except Exception:
                pass
        
        return {
            "is_running": is_running,
            "status": "online" if is_running else "offline",
            "message": "Бот работает" if is_running else "Бот не запущен",
            "timestamp": timestamp,
        }
    except Exception as e:
        logger.error(f"Ошибка при чтении статуса бота: {e}")
        return {
            "is_running": False,
            "status": "unknown",
            "message": f"Ошибка: {str(e)[:50]}",
        }


def find_bot_process() -> int | None:
    """Ищет процесс бота по команде (если PID файл отсутствует)."""
    try:
        if platform.system() == "Windows":
            # Windows: ищем процесс python с bot.main
            result = subprocess.run(
                ["wmic", "process", "where", "commandline like '%bot.main%'", "get", "processid"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if result.returncode == 0:
                lines = result.stdout.strip().split('\n')
                for line in lines:
                    line = line.strip()
                    if line.isdigit():
                        return int(line)
        else:
            # Linux/Mac: используем pgrep или ps
            try:
                result = subprocess.run(
                    ["pgrep", "-f", "bot.main"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if result.returncode == 0 and result.stdout.strip():
                    return int(result.stdout.strip().split('\n')[0])
            except FileNotFoundError:
                # Если pgrep недоступен, используем ps
                result = subprocess.run(
                    ["ps", "aux"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                )
                if result.returncode == 0:
                    for line in result.stdout.split('\n'):
                        if 'bot.main' in line and 'python' in line:
                            parts = line.split()
                            if parts:
                                return int(parts[1])  # PID обычно второй столбец
    except Exception as e:
        logger.debug(f"Ошибка при поиске процесса бота: {e}")
    return None


def get_bot_pid() -> int | None:
    """Получает PID процесса бота из файла или ищет процесс."""
    try:
        # Сначала проверяем файл PID
        if BOT_PID_FILE.exists():
            with open(BOT_PID_FILE, "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
                # Проверяем, что процесс ещё существует
                if platform.system() == "Windows":
                    try:
                        # Проверяем существование процесса на Windows
                        result = subprocess.run(
                            ["tasklist", "/FI", f"PID eq {pid}"],
                            capture_output=True,
                            text=True,
                            timeout=2,
                        )
                        if str(pid) in result.stdout:
                            return pid
                    except Exception:
                        pass
                else:
                    # На Linux/Mac
                    try:
                        os.kill(pid, 0)  # Проверка существования процесса
                        return pid
                    except OSError:
                        pass
            # Если процесс не существует, удаляем файл
            BOT_PID_FILE.unlink()
        
        # Если файла нет или процесс не найден, ищем процесс бота
        found_pid = find_bot_process()
        if found_pid:
            # Сохраняем найденный PID
            save_bot_pid(found_pid)
            return found_pid
        
        return None
    except Exception as e:
        logger.error(f"Ошибка при чтении PID бота: {e}")
        return None


def save_bot_pid(pid: int) -> None:
    """Сохраняет PID процесса бота в файл."""
    try:
        with open(BOT_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(pid))
    except Exception as e:
        logger.error(f"Ошибка при сохранении PID бота: {e}")


def start_bot_process() -> dict:
    """Запускает процесс бота."""
    try:
        # Проверяем, не запущен ли уже бот
        pid = get_bot_pid()
        if pid:
            return {
                "success": False,
                "message": "Бот уже запущен",
                "pid": pid,
            }
        
        # Запускаем бота в фоновом режиме
        if platform.system() == "Windows":
            # Windows: используем CREATE_NEW_PROCESS_GROUP для независимого процесса
            process = subprocess.Popen(
                ["python", "-m", "bot.main"],
                cwd=str(BASE_DIR),
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            # Linux/Mac
            process = subprocess.Popen(
                ["python", "-m", "bot.main"],
                cwd=str(BASE_DIR),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        
        save_bot_pid(process.pid)
        
        # Логируем действие
        if db:
            asyncio.create_task(
                db.log_action(
                    "bot_start",
                    0,
                    0,
                    f"Бот запущен через веб-панель (PID: {process.pid})",
                )
            )
        
        return {
            "success": True,
            "message": f"Бот запущен (PID: {process.pid})",
            "pid": process.pid,
        }
    except Exception as e:
        logger.error(f"Ошибка при запуске бота: {e}", exc_info=True)
        return {
            "success": False,
            "message": f"Ошибка при запуске: {str(e)}",
        }


def stop_bot_process() -> dict:
    """Останавливает процесс бота."""
    try:
        pid = get_bot_pid()
        if not pid:
            return {
                "success": False,
                "message": "Бот не запущен",
            }
        
        # Останавливаем процесс
        if platform.system() == "Windows":
            # Windows: используем taskkill
            try:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(pid)],
                    capture_output=True,
                    timeout=5,
                )
            except subprocess.TimeoutExpired:
                pass
        else:
            # Linux/Mac: отправляем SIGTERM
            try:
                os.kill(pid, 15)  # SIGTERM
                # Ждём немного
                time.sleep(2)
                # Если процесс ещё жив, отправляем SIGKILL
                try:
                    os.kill(pid, 0)  # Проверка существования
                    os.kill(pid, 9)  # SIGKILL
                except OSError:
                    pass
            except OSError:
                pass
        
        # Удаляем файл PID
        if BOT_PID_FILE.exists():
            BOT_PID_FILE.unlink()
        
        # Обновляем файл статуса вручную (так как процесс был принудительно остановлен)
        try:
            status_file = data_dir / "bot_status.json"
            status_data = {
                "status": "offline",
                "timestamp": datetime.now().isoformat(),
                "is_running": False,
            }
            with open(status_file, "w", encoding="utf-8") as f:
                json.dump(status_data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"Не удалось обновить файл статуса: {e}")
        
        # Логируем действие
        if db:
            asyncio.create_task(
                db.log_action(
                    "bot_stop",
                    0,
                    0,
                    f"Бот остановлен через веб-панель (PID: {pid})",
                )
            )
        
        return {
            "success": True,
            "message": f"Бот остановлен (PID: {pid})",
        }
    except Exception as e:
        logger.error(f"Ошибка при остановке бота: {e}", exc_info=True)
        return {
            "success": False,
            "message": f"Ошибка при остановке: {str(e)}",
        }


@app.get("/bot/control", response_class=HTMLResponse)
async def bot_control(
    request: Request,
    user_id: int = Depends(require_auth),
):
    """Страница управления ботом."""
    try:
        bot_status = get_bot_status_from_file()
        bot_pid = get_bot_pid()
        
        return templates.TemplateResponse(
            "bot_control.html",
            {
                "request": request,
                "user_id": user_id,
                "bot_status": bot_status,
                "bot_pid": bot_pid,
            },
        )
    except Exception as e:
        logger.error(f"Error in bot_control: {e}", exc_info=True)
        return templates.TemplateResponse(
            "bot_control.html",
            {
                "request": request,
                "user_id": user_id,
                "error": str(e),
                "bot_status": {"is_running": False, "status": "unknown", "message": "Ошибка"},
            },
        )


@app.get("/stats/admins", response_class=HTMLResponse)
async def stats_admins(
    request: Request,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
    bot_api_instance: BotAPI = Depends(get_bot_api),
):
    """Страница статистики администраторов (оптимизировано с кэшированием)."""
    global _admins_stats_cache, _admins_stats_cache_time
    
    # Проверяем кэш
    current_time = asyncio.get_event_loop().time()
    async with _cache_lock:
        if _admins_stats_cache and (current_time - _admins_stats_cache_time) < _admins_stats_cache_ttl:
            return templates.TemplateResponse(
                "stats_admins.html",
                {
                    "request": request,
                    "user_id": user_id,
                    "admins_stats": _admins_stats_cache,
                },
            )
    
    try:
        # Получаем статистику администраторов
        admins_stats = await database.get_all_admins_statistics()
        
        # Получаем никнеймы администраторов параллельно
        user_info_tasks = []
        for admin in admins_stats:
            admin_id = admin.get("admin_id")
            if admin_id:
                user_info_tasks.append(bot_api_instance.get_user_info(admin_id))
            else:
                user_info_tasks.append(None)
        
        # Ждём все запросы параллельно с таймаутом
        try:
            user_infos = await asyncio.wait_for(
                asyncio.gather(*[task for task in user_info_tasks if task], return_exceptions=True),
                timeout=3.0,
            )
        except asyncio.TimeoutError:
            logger.warning("User info requests timeout")
            user_infos = []
        
        # Обрабатываем результаты
        info_index = 0
        for i, admin in enumerate(admins_stats):
            admin_id = admin.get("admin_id")
            if admin_id:
                try:
                    if info_index < len(user_infos) and not isinstance(user_infos[info_index], Exception):
                        user_info = user_infos[info_index]
                        if user_info.get("success") and user_info.get("user"):
                            admin["username"] = user_info["user"].get("username")
                            admin["full_name"] = user_info["user"].get("full_name")
                        else:
                            admin["username"] = None
                            admin["full_name"] = None
                    else:
                        admin["username"] = None
                        admin["full_name"] = None
                    info_index += 1
                except Exception as e:
                    logger.debug(f"Could not get user info for {admin_id}: {e}")
                    admin["username"] = None
                    admin["full_name"] = None
        
        # Обновляем кэш
        async with _cache_lock:
            _admins_stats_cache = admins_stats
            _admins_stats_cache_time = current_time
        
        return templates.TemplateResponse(
            "stats_admins.html",
            {
                "request": request,
                "user_id": user_id,
                "admins_stats": admins_stats,
            },
        )
    except Exception as e:
        logger.error(f"Error in stats_admins: {e}", exc_info=True)
        return templates.TemplateResponse(
            "stats_admins.html",
            {
                "request": request,
                "user_id": user_id,
                "error": str(e),
                "admins_stats": _admins_stats_cache or [],
            },
        )


@app.get("/stats/admin/{admin_id}", response_class=HTMLResponse)
async def stats_admin_detail(
    request: Request,
    admin_id: int,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
    bot_api_instance: BotAPI = Depends(get_bot_api),
):
    """Детальная страница статистики администратора (оптимизировано)."""
    try:
        # Параллельные запросы для ускорения
        admin_stats_task = database.get_admin_statistics(admin_id)
        user_info_task = bot_api_instance.get_user_info(admin_id)
        
        # Получаем статистику и информацию о пользователе параллельно
        admin_stats, user_info = await asyncio.gather(
            admin_stats_task,
            user_info_task,
            return_exceptions=True,
        )
        
        # Обрабатываем исключения
        if isinstance(admin_stats, Exception):
            logger.error(f"Error fetching admin stats: {admin_stats}")
            admin_stats = {}
        if isinstance(user_info, Exception):
            logger.error(f"Error fetching user info: {user_info}")
            user_info = {}
        
        admin_stats["admin_id"] = admin_id
        
        # Обрабатываем информацию о пользователе
        if user_info.get("success") and user_info.get("user"):
            admin_stats["username"] = user_info["user"].get("username")
            admin_stats["full_name"] = user_info["user"].get("full_name")
            admin_stats["first_name"] = user_info["user"].get("first_name")
            admin_stats["last_name"] = user_info["user"].get("last_name")
        else:
            admin_stats["username"] = None
            admin_stats["full_name"] = None
        
        # Получаем последние действия администратора
        async with database._get_connection() as conn:
            async with conn.execute(
                """
                SELECT action, target_user_id, metadata, created_at
                FROM audit_log
                WHERE moderator_id = ?
                ORDER BY created_at DESC
                LIMIT 50
                """,
                (admin_id,),
            ) as cursor:
                rows = await cursor.fetchall()
                recent_actions = [dict(row) for row in rows]
        
        # Форматируем даты
        from datetime import datetime
        if admin_stats.get("first_action"):
            try:
                if isinstance(admin_stats["first_action"], str):
                    dt = datetime.fromisoformat(admin_stats["first_action"].replace("Z", "+00:00"))
                else:
                    dt = admin_stats["first_action"]
                admin_stats["first_action"] = dt.strftime("%d.%m.%Y %H:%M:%S")
            except Exception:
                pass
        
        if admin_stats.get("last_action"):
            try:
                if isinstance(admin_stats["last_action"], str):
                    dt = datetime.fromisoformat(admin_stats["last_action"].replace("Z", "+00:00"))
                else:
                    dt = admin_stats["last_action"]
                admin_stats["last_action"] = dt.strftime("%d.%m.%Y %H:%M:%S")
            except Exception:
                pass
        
        # Форматируем даты в последних действиях
        for action in recent_actions:
            if action.get("created_at"):
                try:
                    if isinstance(action["created_at"], str):
                        dt = datetime.fromisoformat(action["created_at"].replace("Z", "+00:00"))
                    else:
                        dt = action["created_at"]
                    action["created_at"] = dt.strftime("%d.%m.%Y %H:%M:%S")
                except Exception:
                    pass
        
        return templates.TemplateResponse(
            "admin_profile.html",
            {
                "request": request,
                "user_id": user_id,
                "admin": admin_stats,
                "recent_actions": recent_actions,
            },
        )
    except Exception as e:
        logger.error(f"Error in stats_admin_detail: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Ошибка при загрузке профиля: {str(e)}")


@app.post("/api/bot/start")
async def api_bot_start(
    current_user: int = Depends(require_auth),
):
    """API: Запустить бота."""
    try:
        result = start_bot_process()
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Error in api_bot_start: {e}", exc_info=True)
        return JSONResponse(
            {"success": False, "message": f"Ошибка: {str(e)}"},
            status_code=500,
        )


@app.post("/api/bot/stop")
async def api_bot_stop(
    current_user: int = Depends(require_auth),
):
    """API: Остановить бота."""
    try:
        result = stop_bot_process()
        return JSONResponse(result)
    except Exception as e:
        logger.error(f"Error in api_bot_stop: {e}", exc_info=True)
        return JSONResponse(
            {"success": False, "message": f"Ошибка: {str(e)}"},
            status_code=500,
        )


@app.post("/api/bot/restart")
async def api_bot_restart(
    current_user: int = Depends(require_auth),
):
    """API: Перезапустить бота."""
    try:
        # Останавливаем
        stop_result = stop_bot_process()
        if not stop_result.get("success"):
            return JSONResponse(stop_result)
        
        # Ждём немного
        import asyncio
        await asyncio.sleep(2)
        
        # Запускаем
        start_result = start_bot_process()
        return JSONResponse(start_result)
    except Exception as e:
        logger.error(f"Error in api_bot_restart: {e}", exc_info=True)
        return JSONResponse(
            {"success": False, "message": f"Ошибка: {str(e)}"},
            status_code=500,
        )


@app.post("/api/admin/{admin_id}/delete")
async def delete_admin_profile(
    admin_id: int,
    current_user: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API: Удалить профиль администратора."""
    try:
        # Проверяем, что пользователь не пытается удалить свой профиль
        if admin_id == current_user:
            return JSONResponse(
                {"success": False, "message": "Вы не можете удалить свой собственный профиль."},
                status_code=400,
            )
        
        # Удаляем профиль
        result = await database.delete_admin_profile(admin_id)
        
        if result.get("success"):
            # Инвалидируем кэш статистики администраторов
            global _admins_stats_cache
            async with _cache_lock:
                _admins_stats_cache = None
            
            # Логируем действие
            await database.log_action(
                "delete_admin_profile",
                admin_id,
                current_user,
                f"Удалён профиль администратора {admin_id}. Удалено действий: {result.get('deleted_actions', 0)}",
            )
            
            return JSONResponse({
                "success": True,
                "message": f"Профиль администратора успешно удалён. Удалено действий: {result.get('deleted_actions', 0)}",
                "deleted_actions": result.get("deleted_actions", 0),
            })
        else:
            return JSONResponse(
                {"success": False, "message": "Ошибка при удалении профиля."},
                status_code=500,
            )
    except Exception as e:
        logger.error(f"Error in delete_admin_profile: {e}", exc_info=True)
        return JSONResponse(
            {"success": False, "message": f"Ошибка: {str(e)}"},
            status_code=500,
        )


@app.get("/api/bot/status")
async def api_bot_status(
    current_user: int = Depends(require_auth),
):
    """API: Получить статус бота."""
    try:
        status_info = get_bot_status_from_file()
        pid = get_bot_pid()
        return JSONResponse({
            **status_info,
            "pid": pid,
        })
    except Exception as e:
        logger.error(f"Error in api_bot_status: {e}", exc_info=True)
        return JSONResponse(
            {"success": False, "message": f"Ошибка: {str(e)}"},
            status_code=500,
        )


@app.get("/tickets", response_class=HTMLResponse)
async def tickets_page(
    request: Request,
    status: str | None = None,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Страница управления тикетами поддержки."""
    try:
        tickets = await database.get_all_tickets(status=status, limit=100)
        
        # Форматируем даты
        from datetime import datetime
        for ticket in tickets:
            if ticket.get("created_at"):
                try:
                    if isinstance(ticket["created_at"], str):
                        dt = datetime.fromisoformat(ticket["created_at"].replace("Z", "+00:00"))
                    else:
                        dt = ticket["created_at"]
                    ticket["created_at"] = dt.strftime("%d.%m.%Y %H:%M:%S")
                except Exception:
                    pass
            if ticket.get("updated_at"):
                try:
                    if isinstance(ticket["updated_at"], str):
                        dt = datetime.fromisoformat(ticket["updated_at"].replace("Z", "+00:00"))
                    else:
                        dt = ticket["updated_at"]
                    ticket["updated_at"] = dt.strftime("%d.%m.%Y %H:%M:%S")
                except Exception:
                    pass
        
        return templates.TemplateResponse(
            "tickets.html",
            {
                "request": request,
                "user_id": user_id,
                "tickets": tickets,
                "status_filter": status,
            },
        )
    except Exception as e:
        logger.error(f"Error in tickets_page: {e}", exc_info=True)
        return templates.TemplateResponse(
            "tickets.html",
            {
                "request": request,
                "user_id": user_id,
                "tickets": [],
                "error": str(e),
            },
        )


@app.get("/tickets/{ticket_id}", response_class=HTMLResponse)
async def ticket_detail(
    request: Request,
    ticket_id: int,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """Детальная страница тикета."""
    try:
        ticket = await database.get_ticket(ticket_id)
        if not ticket:
            return templates.TemplateResponse(
                "error_404.html",
                {"request": request, "user_id": user_id, "message": "Тикет не найден"},
            )
        
        messages = await database.get_ticket_messages(ticket_id, include_internal=True)
        
        # Форматируем даты
        from datetime import datetime
        if ticket.get("created_at"):
            try:
                if isinstance(ticket["created_at"], str):
                    dt = datetime.fromisoformat(ticket["created_at"].replace("Z", "+00:00"))
                else:
                    dt = ticket["created_at"]
                ticket["created_at"] = dt.strftime("%d.%m.%Y %H:%M:%S")
            except Exception:
                pass
        
        for msg in messages:
            if msg.get("created_at"):
                try:
                    if isinstance(msg["created_at"], str):
                        dt = datetime.fromisoformat(msg["created_at"].replace("Z", "+00:00"))
                    else:
                        dt = msg["created_at"]
                    msg["created_at"] = dt.strftime("%d.%m.%Y %H:%M:%S")
                except Exception:
                    pass
        
        return templates.TemplateResponse(
            "ticket_detail.html",
            {
                "request": request,
                "user_id": user_id,
                "ticket": ticket,
                "messages": messages,
            },
        )
    except Exception as e:
        logger.error(f"Error in ticket_detail: {e}", exc_info=True)
        return templates.TemplateResponse(
            "error_500.html",
            {"request": request, "user_id": user_id, "error": str(e)},
        )


@app.post("/api/tickets/{ticket_id}/close")
async def close_ticket_api(
    ticket_id: int,
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
):
    """API для закрытия тикета."""
    try:
        success = await database.update_ticket_status(ticket_id, "closed", assigned_to=user_id)
        if success:
            return {"success": True, "message": "Тикет закрыт"}
        return {"success": False, "message": "Ошибка при закрытии тикета"}
    except Exception as e:
        logger.error(f"Error closing ticket: {e}", exc_info=True)
        return {"success": False, "message": str(e)}


@app.get("/api/stats")
async def api_stats(
    user_id: int = Depends(require_auth),
    database: ModerationDatabase = Depends(get_database),
    economy_database: EconomyDatabase = Depends(get_economy_database),
):
    """API: Получить статистику."""
    try:
        # Параллельные запросы
        error_logs_task = database.get_error_logs(limit=5)
        audit_logs_task = database.get_audit_log(limit=5)
        blacklist_task = database.list_blacklist()
        mutes_task = database.get_mutes()
        transactions_task = economy_database.get_transactions(limit=5)
        top_users_task = economy_database.get_top_balance(limit=5)
        tickets_task = database.get_all_tickets(status="open", limit=100)
        
        error_logs, audit_logs, blacklist, mutes, transactions, top_users, open_tickets = await asyncio.gather(
            error_logs_task,
            audit_logs_task,
            blacklist_task,
            mutes_task,
            transactions_task,
            top_users_task,
            tickets_task,
            return_exceptions=True,
        )
        
        # Обрабатываем исключения
        if isinstance(error_logs, Exception):
            error_logs = []
        if isinstance(audit_logs, Exception):
            audit_logs = []
        if isinstance(blacklist, Exception):
            blacklist = []
        if isinstance(mutes, Exception):
            mutes = []
        if isinstance(transactions, Exception):
            transactions = []
        if isinstance(top_users, Exception):
            top_users = []
        if isinstance(open_tickets, Exception):
            open_tickets = []
        
        total_transactions = sum(t.get("amount", 0) for t in transactions if isinstance(transactions, list)) if isinstance(transactions, list) else 0
        
        return JSONResponse({
            "success": True,
            "recent_errors": len(error_logs),
            "recent_actions": len(audit_logs),
            "blacklist_count": len(blacklist),
            "active_mutes": len(mutes),
            "open_tickets": len(open_tickets) if isinstance(open_tickets, list) else 0,
            "recent_transactions": len(transactions) if isinstance(transactions, list) else 0,
            "total_transactions_amount": total_transactions,
            "top_users_count": len(top_users) if isinstance(top_users, list) else 0,
        })
    except Exception as e:
        logger.error(f"Error in api_stats: {e}", exc_info=True)
        return JSONResponse(
            {
                "recent_errors": 0,
                "recent_actions": 0,
                "blacklist_count": 0,
                "active_mutes": 0,
                "recent_transactions": 0,
                "total_transactions_amount": 0,
                "top_users_count": 0,
                "error": str(e),
            },
            status_code=500,
        )
