from __future__ import annotations

import hashlib
import random
import secrets
import string
from typing import Dict, List, Optional

# Курсы валют (примерные, можно подключить API)
CURRENCY_RATES = {
    "USD": 1.0,
    "EUR": 0.92,
    "RUB": 92.0,
    "GBP": 0.79,
    "JPY": 150.0,
    "CNY": 7.2,
    "KZT": 450.0,
    "UAH": 37.0,
}

# Викторины
QUIZZES = [
    {
        "question": "Какая столица России?",
        "options": ["Москва", "Санкт-Петербург", "Казань", "Новосибирск"],
        "correct": 0,
    },
    {
        "question": "Сколько планет в Солнечной системе?",
        "options": ["7", "8", "9", "10"],
        "correct": 1,
    },
    {
        "question": "Кто написал 'Войну и мир'?",
        "options": ["Достоевский", "Толстой", "Чехов", "Тургенев"],
        "correct": 1,
    },
    {
        "question": "Какая самая большая планета?",
        "options": ["Земля", "Марс", "Юпитер", "Сатурн"],
        "correct": 2,
    },
    {
        "question": "В каком году началась Вторая мировая война?",
        "options": ["1939", "1940", "1941", "1938"],
        "correct": 0,
    },
    {
        "question": "Какая самая длинная река в мире?",
        "options": ["Нил", "Амазонка", "Янцзы", "Миссисипи"],
        "correct": 0,
    },
    {
        "question": "Сколько континентов на Земле?",
        "options": ["5", "6", "7", "8"],
        "correct": 2,
    },
    {
        "question": "Какая формула воды?",
        "options": ["H2O", "CO2", "O2", "H2SO4"],
        "correct": 0,
    },
]


async def convert_currency(amount: float, from_currency: str, to_currency: str) -> Optional[float]:
    """Конвертирует валюту"""
    from_currency = from_currency.upper()
    to_currency = to_currency.upper()
    
    if from_currency not in CURRENCY_RATES or to_currency not in CURRENCY_RATES:
        return None
    
    # Конвертируем через USD
    usd_amount = amount / CURRENCY_RATES[from_currency]
    result = usd_amount * CURRENCY_RATES[to_currency]
    
    return round(result, 2)


def generate_password(length: int = 12, include_symbols: bool = True) -> str:
    """Генерирует случайный пароль"""
    if length < 4:
        length = 4
    if length > 50:
        length = 50
    
    chars = string.ascii_letters + string.digits
    if include_symbols:
        chars += "!@#$%^&*"
    
    return ''.join(secrets.choice(chars) for _ in range(length))


def generate_random_number(min_num: int = 1, max_num: int = 100) -> int:
    """Генерирует случайное число"""
    if min_num > max_num:
        min_num, max_num = max_num, min_num
    
    return random.randint(min_num, max_num)


def get_random_quiz() -> Dict:
    """Возвращает случайный вопрос викторины"""
    return random.choice(QUIZZES)


async def get_weather(city: str) -> Optional[str]:
    """Получает погоду для города (заглушка, можно подключить API)"""
    # Это заглушка, в реальности можно использовать OpenWeatherMap API
    cities_weather = {
        "москва": "☀️ +15°C, ясно",
        "санкт-петербург": "☁️ +12°C, облачно",
        "казань": "🌧️ +10°C, дождь",
        "новосибирск": "❄️ -5°C, снег",
        "екатеринбург": "☁️ +8°C, облачно",
    }
    
    city_lower = city.lower()
    for key, value in cities_weather.items():
        if key in city_lower or city_lower in key:
            return f"🌤️ Погода в {city.capitalize()}: {value}"
    
    return f"🌤️ Погода в {city.capitalize()}: ☀️ +20°C, ясно (примерные данные)"


def calculate_hash(text: str, algorithm: str = "md5") -> Optional[str]:
    """Вычисляет хеш текста"""
    algorithm = algorithm.lower()
    
    try:
        if algorithm == "md5":
            return hashlib.md5(text.encode()).hexdigest()
        elif algorithm == "sha1":
            return hashlib.sha1(text.encode()).hexdigest()
        elif algorithm == "sha256":
            return hashlib.sha256(text.encode()).hexdigest()
        else:
            return None
    except Exception:
        return None


def flip_coin() -> str:
    """Подбрасывает монетку"""
    return "🪙 Орёл" if random.choice([True, False]) else "🪙 Решка"


def roll_dice(sides: int = 6) -> int:
    """Бросает кубик"""
    if sides < 2:
        sides = 2
    if sides > 100:
        sides = 100
    
    return random.randint(1, sides)


def get_random_advice() -> str:
    """Возвращает случайный совет"""
    advice_list = [
        "💡 Не откладывай на завтра то, что можно сделать сегодня",
        "💡 Учись на ошибках других",
        "💡 Верь в себя, и всё получится",
        "💡 Терпение и труд всё перетрут",
        "💡 Лучше синица в руках, чем журавль в небе",
        "💡 Дорогу осилит идущий",
        "💡 Век живи — век учись",
        "💡 Без труда не вытащишь и рыбку из пруда",
    ]
    return random.choice(advice_list)


def get_random_fact() -> str:
    """Возвращает случайный факт"""
    facts = [
        "🐋 Синий кит — самое большое животное на Земле",
        "🌍 Земля вращается со скоростью около 1670 км/ч",
        "🧠 Человеческий мозг использует около 20% энергии тела",
        "🐝 Пчёлы могут распознавать человеческие лица",
        "🌊 Океаны покрывают 71% поверхности Земли",
        "🔥 Молния в 5 раз горячее поверхности Солнца",
        "🐙 У осьминога три сердца",
        "🌙 Луна удаляется от Земли на 3.8 см в год",
    ]
    return random.choice(facts)

