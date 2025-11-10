from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

import aiosqlite

logger = logging.getLogger(__name__)


class EconomyDatabase:
    """
    Высокопроизводительная база данных для экономики бота.
    Оптимизирована для максимальной скорости и отклика.
    """

    def __init__(self, path: Path, pool_size: int = 15) -> None:
        self._path = path
        self._pool_size = pool_size
        self._pool: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue(maxsize=pool_size)
        self._pool_initialized = False
        self._init_lock = asyncio.Lock()
        
        # Кэш балансов для мгновенного доступа
        self._balance_cache: dict[int, int] = {}
        self._cache_lock = asyncio.Lock()
        self._cache_ttl = 1  # TTL кэша в секундах (минимальный для синхронизации между ботом и панелью)
        self._cache_timestamps: dict[int, float] = {}

    async def _init_pool(self) -> None:
        """Инициализирует пул соединений."""
        if self._pool_initialized:
            return
        
        async with self._init_lock:
            if self._pool_initialized:
                return
            
            # Оптимизация: создаём соединения параллельно
            connections = []
            for _ in range(self._pool_size):
                conn = await aiosqlite.connect(
                    self._path,
                    timeout=10.0,  # Уменьшен таймаут
                    isolation_level=None,
                )
                conn.row_factory = aiosqlite.Row
                connections.append(conn)
            
            # Настраиваем все соединения параллельно
            setup_tasks = []
            for conn in connections:
                setup_tasks.append(self._setup_connection(conn))
            
            await asyncio.gather(*setup_tasks)
            
            # Добавляем в пул
            for conn in connections:
                await self._pool.put(conn)
            
            self._pool_initialized = True
            logger.info(f"Economy database pool initialized with {self._pool_size} connections")
    
    async def _setup_connection(self, conn: aiosqlite.Connection) -> None:
        """Настраивает одно соединение."""
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.execute("PRAGMA cache_size=-256000")  # 256MB кэш (увеличено)
        await conn.execute("PRAGMA temp_store=MEMORY")
        await conn.execute("PRAGMA mmap_size=1073741824")  # 1GB mmap (увеличено)
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute("PRAGMA busy_timeout=5000")
        await conn.execute("PRAGMA optimize")  # Автоматическая оптимизация
        await conn.execute("PRAGMA threads=4")  # Использование нескольких потоков

    @asynccontextmanager
    async def _get_connection(self) -> AsyncIterator[aiosqlite.Connection]:
        """Получает соединение из пула."""
        await self._init_pool()
        conn = await self._pool.get()
        try:
            yield conn
        finally:
            await self._pool.put(conn)

    async def init(self) -> None:
        """Инициализирует базу данных и создает таблицы с индексами."""
        async with self._get_connection() as conn:
            await conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;
                PRAGMA cache_size=-128000;
                PRAGMA temp_store=MEMORY;
                PRAGMA foreign_keys=ON;
                PRAGMA busy_timeout=5000;

                -- Балансы пользователей (основная таблица)
                CREATE TABLE IF NOT EXISTS user_balance (
                    user_id INTEGER PRIMARY KEY,
                    balance INTEGER NOT NULL DEFAULT 0,
                    last_work_time INTEGER,
                    total_earned INTEGER DEFAULT 0,
                    total_spent INTEGER DEFAULT 0,
                    total_won INTEGER DEFAULT 0,
                    total_lost INTEGER DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                -- Транзакции (для истории)
                CREATE TABLE IF NOT EXISTS transactions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    amount INTEGER NOT NULL,
                    transaction_type TEXT NOT NULL,
                    description TEXT,
                    related_user_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );

                -- Индексы для максимальной производительности
                CREATE INDEX IF NOT EXISTS idx_user_balance_balance ON user_balance(balance DESC);
                CREATE INDEX IF NOT EXISTS idx_user_balance_updated ON user_balance(updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_user_id ON transactions(user_id);
                CREATE INDEX IF NOT EXISTS idx_transactions_created_at ON transactions(created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_transactions_type ON transactions(transaction_type);
                CREATE INDEX IF NOT EXISTS idx_transactions_user_type ON transactions(user_id, transaction_type);
                """
            )
            await conn.commit()
        
        logger.info("Economy database initialized successfully")

    # ========== Балансы ==========

    async def get_balance(self, user_id: int, force_refresh: bool = False) -> int:
        """Получает баланс пользователя (с кэшированием).
        
        Args:
            user_id: ID пользователя
            force_refresh: Если True, игнорирует кэш и читает из БД
        """
        # Проверяем кэш только если не требуется принудительное обновление
        if not force_refresh:
            async with self._cache_lock:
                if user_id in self._balance_cache:
                    timestamp = self._cache_timestamps.get(user_id, 0)
                    current_time = asyncio.get_event_loop().time()
                    if (current_time - timestamp) < self._cache_ttl:
                        return self._balance_cache[user_id]
        
        # Читаем из базы данных
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT balance FROM user_balance WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            
            if row:
                balance = row["balance"]
            else:
                # Создаём запись атомарно
                await conn.execute(
                    "INSERT INTO user_balance (user_id, balance) VALUES (?, 0)",
                    (user_id,),
                )
                await conn.commit()
                balance = 0
            
            # Обновляем кэш
            async with self._cache_lock:
                self._balance_cache[user_id] = balance
                self._cache_timestamps[user_id] = asyncio.get_event_loop().time()
            
            return balance

    async def add_balance(
        self,
        user_id: int,
        amount: int,
        transaction_type: str,
        description: str | None = None,
        related_user_id: int | None = None,
    ) -> int:
        """Добавляет средства на баланс. Возвращает новый баланс."""
        async with self._get_connection() as conn:
            await conn.execute("BEGIN")
            try:
                # Получаем или создаём баланс
                cursor = await conn.execute(
                    "SELECT balance, total_earned FROM user_balance WHERE user_id = ?",
                    (user_id,),
                )
                row = await cursor.fetchone()
                
                if row:
                    new_balance = row["balance"] + amount
                    total_earned = row["total_earned"] + (amount if amount > 0 else 0)
                    await conn.execute(
                        """
                        UPDATE user_balance 
                        SET balance = ?, total_earned = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = ?
                        """,
                        (new_balance, total_earned, user_id),
                    )
                else:
                    new_balance = amount
                    total_earned = amount if amount > 0 else 0
                    await conn.execute(
                        """
                        INSERT INTO user_balance (user_id, balance, total_earned)
                        VALUES (?, ?, ?)
                        """,
                        (user_id, new_balance, total_earned),
                    )
                
                # Записываем транзакцию
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, amount, transaction_type, description, related_user_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, amount, transaction_type, description, related_user_id),
                )
                
                await conn.commit()
                
                # Обновляем кэш
                async with self._cache_lock:
                    self._balance_cache[user_id] = new_balance
                    self._cache_timestamps[user_id] = asyncio.get_event_loop().time()
                
                return new_balance
            except Exception:
                await conn.rollback()
                raise

    async def subtract_balance(
        self,
        user_id: int,
        amount: int,
        transaction_type: str,
        description: str | None = None,
        related_user_id: int | None = None,
    ) -> tuple[bool, int]:
        """Списывает средства с баланса. Возвращает (успех, новый_баланс)."""
        async with self._get_connection() as conn:
            await conn.execute("BEGIN")
            try:
                cursor = await conn.execute(
                    "SELECT balance, total_spent FROM user_balance WHERE user_id = ?",
                    (user_id,),
                )
                row = await cursor.fetchone()
                
                if not row:
                    await conn.execute("ROLLBACK")
                    return False, 0
                
                current_balance = row["balance"]
                if current_balance < amount:
                    await conn.execute("ROLLBACK")
                    return False, current_balance
                
                new_balance = current_balance - amount
                total_spent = row["total_spent"] + amount
                
                await conn.execute(
                    """
                    UPDATE user_balance 
                    SET balance = ?, total_spent = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE user_id = ?
                    """,
                    (new_balance, total_spent, user_id),
                )
                
                await conn.execute(
                    """
                    INSERT INTO transactions (user_id, amount, transaction_type, description, related_user_id)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, -amount, transaction_type, description, related_user_id),
                )
                
                await conn.commit()
                
                # Обновляем кэш
                async with self._cache_lock:
                    self._balance_cache[user_id] = new_balance
                    self._cache_timestamps[user_id] = asyncio.get_event_loop().time()
                
                return True, new_balance
            except Exception:
                await conn.rollback()
                raise

    async def set_balance(
        self,
        user_id: int,
        balance: int,
        transaction_type: str,
        description: str | None = None,
    ) -> None:
        """Устанавливает баланс напрямую (для админов)."""
        async with self._get_connection() as conn:
            await conn.execute("BEGIN")
            try:
                cursor = await conn.execute(
                    "SELECT balance FROM user_balance WHERE user_id = ?",
                    (user_id,),
                )
                row = await cursor.fetchone()
                
                if row:
                    old_balance = row["balance"]
                    difference = balance - old_balance
                    await conn.execute(
                        """
                        UPDATE user_balance 
                        SET balance = ?, updated_at = CURRENT_TIMESTAMP
                        WHERE user_id = ?
                        """,
                        (balance, user_id),
                    )
                else:
                    difference = balance
                    await conn.execute(
                        "INSERT INTO user_balance (user_id, balance) VALUES (?, ?)",
                        (user_id, balance),
                    )
                
                # Записываем транзакцию
                if difference != 0:
                    await conn.execute(
                        """
                        INSERT INTO transactions (user_id, amount, transaction_type, description)
                        VALUES (?, ?, ?, ?)
                        """,
                        (user_id, difference, transaction_type, description),
                    )
                
                await conn.commit()
                
                # Обновляем кэш
                async with self._cache_lock:
                    self._balance_cache[user_id] = balance
                    self._cache_timestamps[user_id] = asyncio.get_event_loop().time()
            except Exception:
                await conn.rollback()
                raise

    async def set_last_work_time(self, user_id: int, timestamp: int) -> None:
        """Устанавливает время последней работы."""
        async with self._get_connection() as conn:
            await conn.execute(
                """
                INSERT INTO user_balance (user_id, last_work_time, balance)
                VALUES (?, ?, 0)
                ON CONFLICT(user_id) DO UPDATE SET last_work_time = ?
                """,
                (user_id, timestamp, timestamp),
            )
            await conn.commit()

    async def get_last_work_time(self, user_id: int) -> int | None:
        """Получает время последней работы."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                "SELECT last_work_time FROM user_balance WHERE user_id = ?", (user_id,)
            )
            row = await cursor.fetchone()
            return row["last_work_time"] if row and row["last_work_time"] else None

    async def get_top_balance(self, limit: int = 10) -> list[tuple[int, int]]:
        """Получает топ пользователей по балансу."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT user_id, balance 
                FROM user_balance 
                ORDER BY balance DESC 
                LIMIT ?
                """,
                (limit,),
            )
            return [(row["user_id"], row["balance"]) for row in await cursor.fetchall()]

    async def get_transactions(
        self, user_id: int | None = None, limit: int = 50
    ) -> list[dict]:
        """Получает транзакции (для пользователя или все)."""
        async with self._get_connection() as conn:
            if user_id:
                cursor = await conn.execute(
                    """
                    SELECT id, user_id, amount, transaction_type, description, related_user_id, created_at
                    FROM transactions
                    WHERE user_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (user_id, limit),
                )
            else:
                cursor = await conn.execute(
                    """
                    SELECT id, user_id, amount, transaction_type, description, related_user_id, created_at
                    FROM transactions
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (limit,),
                )
            return [dict(row) for row in await cursor.fetchall()]

    async def get_user_stats(self, user_id: int) -> dict:
        """Получает статистику пользователя."""
        async with self._get_connection() as conn:
            cursor = await conn.execute(
                """
                SELECT balance, total_earned, total_spent, total_won, total_lost
                FROM user_balance
                WHERE user_id = ?
                """,
                (user_id,),
            )
            row = await cursor.fetchone()
            if row:
                return {
                    "balance": row["balance"],
                    "total_earned": row["total_earned"],
                    "total_spent": row["total_spent"],
                    "total_won": row["total_won"],
                    "total_lost": row["total_lost"],
                }
            return {
                "balance": 0,
                "total_earned": 0,
                "total_spent": 0,
                "total_won": 0,
                "total_lost": 0,
            }

    async def invalidate_cache(self, user_id: int | None = None) -> None:
        """Инвалидирует кэш."""
        async with self._cache_lock:
            if user_id:
                self._balance_cache.pop(user_id, None)
                self._cache_timestamps.pop(user_id, None)
            else:
                self._balance_cache.clear()
                self._cache_timestamps.clear()

    async def sync_wal(self) -> None:
        """Синхронизирует WAL файлы с основной базой данных (checkpoint)."""
        try:
            async with self._get_connection() as conn:
                # Выполняем checkpoint для синхронизации WAL файлов
                await conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                await conn.commit()
                logger.info("WAL checkpoint completed for economy database")
        except Exception as e:
            logger.warning(f"Failed to sync WAL files: {e}")

    async def close(self) -> None:
        """Закрывает все соединения в пуле."""
        while not self._pool.empty():
            try:
                conn = await asyncio.wait_for(self._pool.get(), timeout=1.0)
                await conn.close()
            except asyncio.TimeoutError:
                break
        self._pool_initialized = False

