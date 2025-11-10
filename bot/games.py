from __future__ import annotations

import logging
import random
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

from telegram import Update
from telegram.ext import ContextTypes

logger = logging.getLogger(__name__)


class MafiaRole(Enum):
    """Роли в игре Мафия"""
    MAFIA = "mafia"  # Мафия
    SHERIFF = "sheriff"  # Шериф
    DOCTOR = "doctor"  # Доктор
    CIVILIAN = "civilian"  # Мирный житель


class GamePhase(Enum):
    """Фазы игры"""
    WAITING = "waiting"  # Ожидание игроков
    NIGHT = "night"  # Ночь
    DAY = "day"  # День
    VOTING = "voting"  # Голосование
    FINISHED = "finished"  # Игра завершена


@dataclass
class MafiaPlayer:
    """Игрок в Мафию"""
    user_id: int
    username: str
    role: Optional[MafiaRole] = None
    is_alive: bool = True
    votes_received: int = 0
    voted_for: Optional[int] = None
    night_action_target: Optional[int] = None
    night_action_done: bool = False


@dataclass
class MafiaGame:
    """Игра Мафия"""
    chat_id: int
    players: Dict[int, MafiaPlayer] = field(default_factory=dict)
    phase: GamePhase = GamePhase.WAITING
    day_number: int = 0
    mafia_wins: bool = False
    civilians_wins: bool = False
    message_id: Optional[int] = None
    night_votes: Dict[int, int] = field(default_factory=dict)  # mafia_id -> target_id
    sheriff_check: Optional[int] = None
    doctor_protect: Optional[int] = None
    last_killed: Optional[int] = None


# Хранилище активных игр
active_games: Dict[int, MafiaGame] = {}


def get_role_distribution(player_count: int) -> Dict[MafiaRole, int]:
    """Определяет распределение ролей в зависимости от количества игроков"""
    if player_count < 4:
        return {}
    
    mafia_count = max(1, player_count // 4)
    has_sheriff = player_count >= 6
    has_doctor = player_count >= 8
    
    roles = {MafiaRole.MAFIA: mafia_count, MafiaRole.CIVILIAN: player_count - mafia_count}
    
    if has_sheriff:
        roles[MafiaRole.SHERIFF] = 1
        roles[MafiaRole.CIVILIAN] -= 1
    
    if has_doctor:
        roles[MafiaRole.DOCTOR] = 1
        roles[MafiaRole.CIVILIAN] -= 1
    
    return roles


def assign_roles(game: MafiaGame) -> None:
    """Назначает роли игрокам"""
    player_list = list(game.players.values())
    random.shuffle(player_list)
    
    role_dist = get_role_distribution(len(player_list))
    role_list = []
    
    for role, count in role_dist.items():
        role_list.extend([role] * count)
    
    random.shuffle(role_list)
    
    for player, role in zip(player_list, role_list):
        player.role = role


async def start_mafia_game(chat_id: int) -> Optional[MafiaGame]:
    """Начинает новую игру Мафия"""
    if chat_id in active_games:
        return None  # Игра уже идет
    
    game = MafiaGame(chat_id=chat_id)
    active_games[chat_id] = game
    return game


async def join_mafia_game(chat_id: int, user_id: int, username: str) -> bool:
    """Добавляет игрока в игру"""
    if chat_id not in active_games:
        return False
    
    game = active_games[chat_id]
    
    if game.phase != GamePhase.WAITING:
        return False
    
    if user_id in game.players:
        return False  # Уже в игре
    
    if len(game.players) >= 15:
        return False  # Максимум игроков
    
    game.players[user_id] = MafiaPlayer(user_id=user_id, username=username)
    return True


async def leave_mafia_game(chat_id: int, user_id: int) -> bool:
    """Удаляет игрока из игры"""
    if chat_id not in active_games:
        return False
    
    game = active_games[chat_id]
    
    if game.phase != GamePhase.WAITING:
        return False
    
    if user_id not in game.players:
        return False
    
    del game.players[user_id]
    
    if len(game.players) == 0:
        del active_games[chat_id]
    
    return True


async def start_mafia_round(game: MafiaGame) -> bool:
    """Начинает раунд игры (минимум 4 игрока)"""
    if len(game.players) < 4:
        return False
    
    assign_roles(game)
    game.phase = GamePhase.NIGHT
    game.day_number = 1
    
    return True


def get_alive_players(game: MafiaGame) -> List[MafiaPlayer]:
    """Возвращает список живых игроков"""
    return [p for p in game.players.values() if p.is_alive]


def get_mafia_players(game: MafiaGame) -> List[MafiaPlayer]:
    """Возвращает список мафии"""
    return [p for p in get_alive_players(game) if p.role == MafiaRole.MAFIA]


def get_civilian_players(game: MafiaGame) -> List[MafiaPlayer]:
    """Возвращает список мирных жителей"""
    return [p for p in get_alive_players(game) if p.role != MafiaRole.MAFIA]


def check_game_end(game: MafiaGame) -> bool:
    """Проверяет условия окончания игры"""
    mafia = get_mafia_players(game)
    civilians = get_civilian_players(game)
    
    if len(mafia) == 0:
        game.civilians_wins = True
        game.phase = GamePhase.FINISHED
        return True
    
    if len(mafia) >= len(civilians):
        game.mafia_wins = True
        game.phase = GamePhase.FINISHED
        return True
    
    return False


async def process_night_phase(game: MafiaGame) -> str:
    """Обрабатывает ночную фазу"""
    game.night_votes.clear()
    game.sheriff_check = None
    game.doctor_protect = None
    game.last_killed = None
    
    # Сбрасываем действия игроков
    for player in game.players.values():
        player.night_action_done = False
        player.night_action_target = None
    
    alive = get_alive_players(game)
    mafia = get_mafia_players(game)
    
    result = f"🌙 <b>Ночь {game.day_number}</b>\n\n"
    result += f"👥 Игроков в игре: {len(alive)}\n"
    result += f"🔴 Мафия выбирает жертву...\n\n"
    result += "⏳ Ожидание действий игроков..."
    
    return result


async def process_day_phase(game: MafiaGame) -> str:
    """Обрабатывает дневную фазу"""
    # Подсчитываем голоса мафии
    if game.night_votes:
        vote_counts: Dict[int, int] = {}
        for target_id in game.night_votes.values():
            vote_counts[target_id] = vote_counts.get(target_id, 0) + 1
        
        # Выбираем жертву (большинство голосов)
        if vote_counts:
            target_id = max(vote_counts.items(), key=lambda x: x[1])[0]
            
            # Проверяем защиту доктора
            if game.doctor_protect == target_id:
                result = f"☀️ <b>День {game.day_number}</b>\n\n"
                result += "🛡️ Доктор спас игрока от мафии!\n"
                result += "👤 Жертва осталась жива.\n\n"
            else:
                # Убиваем игрока
                if target_id in game.players:
                    game.players[target_id].is_alive = False
                    game.last_killed = target_id
                    killed_player = game.players[target_id]
                    result = f"☀️ <b>День {game.day_number}</b>\n\n"
                    result += f"💀 <b>Убит:</b> {killed_player.username}\n"
                    result += f"🎭 <b>Роль:</b> {killed_player.role.value if killed_player.role else 'Неизвестно'}\n\n"
                else:
                    result = f"☀️ <b>День {game.day_number}</b>\n\n"
                    result += "❌ Ошибка: игрок не найден\n\n"
        else:
            result = f"☀️ <b>День {game.day_number}</b>\n\n"
            result += "🌙 Ночь прошла спокойно.\n\n"
    else:
        result = f"☀️ <b>День {game.day_number}</b>\n\n"
        result += "🌙 Ночь прошла спокойно.\n\n"
    
    # Проверяем окончание игры
    if check_game_end(game):
        result += await get_game_end_message(game)
        return result
    
    alive = get_alive_players(game)
    result += f"👥 Осталось игроков: {len(alive)}\n\n"
    result += "🗳️ Начинается голосование за исключение..."
    
    game.phase = GamePhase.VOTING
    
    return result


async def get_game_end_message(game: MafiaGame) -> str:
    """Возвращает сообщение об окончании игры"""
    result = "🎮 <b>ИГРА ОКОНЧЕНА!</b>\n\n"
    
    if game.mafia_wins:
        result += "🔴 <b>ПОБЕДИЛА МАФИЯ!</b>\n\n"
    else:
        result += "🟢 <b>ПОБЕДИЛИ МИРНЫЕ ЖИТЕЛИ!</b>\n\n"
    
    result += "🎭 <b>Роли игроков:</b>\n"
    for player in game.players.values():
        role_emoji = {
            MafiaRole.MAFIA: "🔴",
            MafiaRole.SHERIFF: "👮",
            MafiaRole.DOCTOR: "⚕️",
            MafiaRole.CIVILIAN: "🟢"
        }
        emoji = role_emoji.get(player.role, "❓")
        status = "✅" if player.is_alive else "💀"
        result += f"{emoji} {status} {player.username} — {player.role.value if player.role else 'Неизвестно'}\n"
    
    # Удаляем игру
    if game.chat_id in active_games:
        del active_games[game.chat_id]
    
    return result


async def vote_mafia_kill(game: MafiaGame, mafia_id: int, target_id: int) -> bool:
    """Голосование мафии за убийство"""
    if game.phase != GamePhase.NIGHT:
        return False
    
    mafia_player = game.players.get(mafia_id)
    if not mafia_player or mafia_player.role != MafiaRole.MAFIA or not mafia_player.is_alive:
        return False
    
    target_player = game.players.get(target_id)
    if not target_player or not target_player.is_alive:
        return False
    
    game.night_votes[mafia_id] = target_id
    mafia_player.night_action_done = True
    mafia_player.night_action_target = target_id
    
    return True


async def sheriff_check_player(game: MafiaGame, sheriff_id: int, target_id: int) -> bool:
    """Шериф проверяет игрока"""
    if game.phase != GamePhase.NIGHT:
        return False
    
    sheriff_player = game.players.get(sheriff_id)
    if not sheriff_player or sheriff_player.role != MafiaRole.SHERIFF or not sheriff_player.is_alive:
        return False
    
    target_player = game.players.get(target_id)
    if not target_player or not target_player.is_alive:
        return False
    
    game.sheriff_check = target_id
    sheriff_player.night_action_done = True
    sheriff_player.night_action_target = target_id
    
    return True


async def doctor_protect_player(game: MafiaGame, doctor_id: int, target_id: int) -> bool:
    """Доктор защищает игрока"""
    if game.phase != GamePhase.NIGHT:
        return False
    
    doctor_player = game.players.get(doctor_id)
    if not doctor_player or doctor_player.role != MafiaRole.DOCTOR or not doctor_player.is_alive:
        return False
    
    target_player = game.players.get(target_id)
    if not target_player or not target_player.is_alive:
        return False
    
    game.doctor_protect = target_id
    doctor_player.night_action_done = True
    doctor_player.night_action_target = target_id
    
    return True


async def vote_kick_player(game: MafiaGame, voter_id: int, target_id: int) -> bool:
    """Голосование за исключение игрока"""
    if game.phase != GamePhase.VOTING:
        return False
    
    voter = game.players.get(voter_id)
    if not voter or not voter.is_alive:
        return False
    
    target = game.players.get(target_id)
    if not target or not target.is_alive:
        return False
    
    if voter.voted_for is not None:
        return False  # Уже проголосовал
    
    voter.voted_for = target_id
    target.votes_received += 1
    
    return True


async def process_voting_phase(game: MafiaGame) -> str:
    """Обрабатывает фазу голосования"""
    alive = get_alive_players(game)
    
    # Проверяем, все ли проголосовали
    voted_count = sum(1 for p in alive if p.voted_for is not None)
    
    if voted_count < len(alive):
        result = f"🗳️ <b>Голосование (День {game.day_number})</b>\n\n"
        result += f"👥 Проголосовало: {voted_count}/{len(alive)}\n\n"
        
        # Показываем текущие голоса
        vote_counts: Dict[int, int] = {}
        for player in alive:
            if player.voted_for:
                vote_counts[player.voted_for] = vote_counts.get(player.voted_for, 0) + 1
        
        if vote_counts:
            result += "📊 <b>Текущие голоса:</b>\n"
            for target_id, votes in sorted(vote_counts.items(), key=lambda x: x[1], reverse=True):
                target = game.players[target_id]
                result += f"• {target.username}: {votes} голосов\n"
        
        return result
    
    # Все проголосовали, определяем исключенного
    max_votes = max((p.votes_received for p in alive), default=0)
    excluded = [p for p in alive if p.votes_received == max_votes]
    
    if len(excluded) == 1:
        excluded_player = excluded[0]
        excluded_player.is_alive = False
        game.last_killed = excluded_player.user_id
        
        result = f"🗳️ <b>Результат голосования</b>\n\n"
        result += f"💀 <b>Исключен:</b> {excluded_player.username}\n"
        result += f"🎭 <b>Роль:</b> {excluded_player.role.value if excluded_player.role else 'Неизвестно'}\n\n"
    else:
        result = f"🗳️ <b>Результат голосования</b>\n\n"
        result += "🤝 Ничья! Никто не исключен.\n\n"
    
    # Проверяем окончание игры
    if check_game_end(game):
        result += await get_game_end_message(game)
        return result
    
    # Сбрасываем голоса и переходим к ночи
    for player in game.players.values():
        player.votes_received = 0
        player.voted_for = None
    
    game.day_number += 1
    game.phase = GamePhase.NIGHT
    
    result += f"🌙 Начинается ночь {game.day_number}..."
    
    return result

