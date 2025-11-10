# Инструкция по развертыванию бота на хостинге

## Требования

1. Python 3.12+
2. Файл `.env` с настройками бота

## Настройка .env файла

Создайте файл `.env` в корне проекта `qwerty/` со следующим содержимым:

```
TELEGRAM_BOT_TOKEN=ваш_токен_бота
TELEGRAM_SUPERUSERS=123456789,987654321
TELEGRAM_DB_PATH=data/moderation.db
TELEGRAM_ECONOMY_DB_PATH=data/economy.db
```

## Структура проекта

```
qwerty/
├── bot/              # Код бота
├── data/             # Базы данных (создаются автоматически)
├── .env              # Настройки (не коммитится в git)
├── Dockerfile       # Конфигурация Docker
├── requirements.txt  # Зависимости Python
└── run.py            # Точка входа для запуска
```

## Запуск через Docker

```bash
docker build -t telegram-bot .
docker run -d --name bot --env-file .env telegram-bot
```

## Запуск без Docker

```bash
pip install -r requirements.txt
python run.py
```

## Важные замечания

- Убедитесь, что файл `.env` содержит правильный токен бота
- Директория `data/` будет создана автоматически при первом запуске
- Базы данных создаются автоматически при инициализации

