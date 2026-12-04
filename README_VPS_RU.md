# Telegram Paid Media Bot — VPS + GitHub

## Важно
- Не загружайте `.env`, базу данных, резервные копии и токен в GitHub.
- Репозиторий GitHub лучше держать **Private**.
- Если действующий токен уже попадал в публичный репозиторий или кому-либо передавался, отзовите его через BotFather и создайте новый.
- Запускайте только один экземпляр бота, использующий одну SQLite-базу.

## Что находится в проекте
- `bot.py` — код бота (публикует материал сразу после ввода цены и подписи; история сохраняется в SQLite).
- `.env.example` — пример переменных, без секретов.
- `.gitignore` — исключает секреты, базу, кэш и резервные копии.
- `requirements.txt` — зависимости Python.

## Ubuntu 22.04/24.04: установка

Выполните по очереди в SSH-консоли. Замените `ВАШ_GITHUB_РЕПОЗИТОРИЙ` адресом своего приватного репозитория.

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip git
sudo mkdir -p /opt/telegram-paid-bot/app /opt/telegram-paid-bot/data
sudo chown -R "$USER":"$USER" /opt/telegram-paid-bot
cd /opt/telegram-paid-bot/app
git clone ВАШ_GITHUB_РЕПОЗИТОРИЙ .
python3 -m venv .venv
. .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
cp .env.example .env
nano .env
```

В `.env` укажите реальные значения `BOT_TOKEN` и `ADMIN_IDS`. `CHANNELS` можно оставить пустым и добавить каналы через меню бота. Сохранить nano: `Ctrl+O`, Enter; выйти: `Ctrl+X`.

Затем защитите файл и проверьте запуск:

```bash
chmod 600 .env
python bot.py
```

Когда бот запустится, остановить тестовый запуск можно `Ctrl+C`.

## Автозапуск через systemd

Создайте сервис:

```bash
sudo nano /etc/systemd/system/telegram-paid-bot.service
```

Вставьте, заменив `ВАШ_ПОЛЬЗОВАТЕЛЬ` на имя пользователя Ubuntu:

```ini
[Unit]
Description=Telegram Paid Media Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=ВАШ_ПОЛЬЗОВАТЕЛЬ
WorkingDirectory=/opt/telegram-paid-bot/app
EnvironmentFile=/opt/telegram-paid-bot/app/.env
ExecStart=/opt/telegram-paid-bot/app/.venv/bin/python /opt/telegram-paid-bot/app/bot.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Активируйте:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now telegram-paid-bot
sudo systemctl status telegram-paid-bot
```

Логи:

```bash
sudo journalctl -u telegram-paid-bot -f
```

## Обновление кода из GitHub

```bash
cd /opt/telegram-paid-bot/app
git pull
.venv/bin/pip install -r requirements.txt
sudo systemctl restart telegram-paid-bot
```

Не удаляйте `/opt/telegram-paid-bot/data/bot_data.sqlite3`: там хранятся настройки, каналы и история.
