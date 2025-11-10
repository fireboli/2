# Telegram Bot - Qwerty

Папка для развертывания бота на хостинге.

## Установка

1. Установите зависимости:
```bash
pip install -r requirements.txt
```

2. Создайте файл `.env` с настройками:
```
TELEGRAM_BOT_TOKEN=your_token_here
TELEGRAM_SUPERUSERS=user_id1,user_id2
TELEGRAM_DB_PATH=data/moderation.db
TELEGRAM_ECONOMY_DB_PATH=data/economy.db
WEB_PANEL_DOMAIN=your_domain.com
```

3. Запустите бота:
```bash
python -m bot.main
```

Или на Windows:
```bash
run.bat
```

## Структура

- `bot/` - исходный код бота
- `data/` - базы данных и данные бота
- `requirements.txt` - зависимости Python
- `.env` - конфигурация (создайте вручную)
- `run.bat` - скрипт запуска для Windows


