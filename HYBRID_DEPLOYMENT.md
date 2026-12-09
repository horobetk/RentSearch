# RentSearch Hybrid 24/7 Architecture Guide (Вариант 2)

Этот режим позволяет запустить `@searchrent2356bot` и полноэкранный **Mini App 2.0** **полностью без вашего компьютера и без платных VPS**, а также даёт **готовую миграцию в 1 команду** на Telegram Serverless (`tgcloud`), как только BotFather снимет ваш аккаунт с waitlist.

---

## Как работает гибридная схема сейчас

1. **Фронтенд (Mini App 2.0 `app.html`):** бесплатно хостится на **GitHub Pages** (`https://<ваш-логин>.github.io/RentSearch/app.html`) через готовый workflow `.github/workflows/deploy-webapp.yml`. Содержит 4 вкладки:
   - **🏠 Лента:** карусель всех фото, `zł/m²` / `€/m²`, `🔥 Снижение цены`, доезд на авто/транспорте, супермаркет, анти-скам щит `🛡️`.
   - **❤️ Избранное:** сохранённые варианты.
   - **⚙️ Карта и настройки:** фильтры Аренда/Покупка, Квартира/Дом, интерактивная карта Leaflet с рисованием и перетаскиванием полигона.
   - **🛡️ Админ:** управление доступом пользователей и ручной запуск поиска.
2. **24/7 Обработчик бота и API (Google Apps Script):** файл `google_apps_script/code.gs` обрабатывает Telegram Webhook 24/7 бесплатно, хранит whitelist пользователей во вкладке `Users & Access`, отвечает на `/start`, `/settings`, `/wishlist`, `/admin`, `/approve`, `/ban`, `/check_now` и обслуживает REST-запросы Mini App (`?action=get_listings`, `get_preferences`, `get_wishlist`, `save_preferences`, `set_decision`).
3. **Скрапер + Gemini Vision (GitHub Actions):** workflow `.github/workflows/scheduled-scan.yml` запускается по cron каждые 2 часа (`0 */2 * * *`), парсит Otodom/OLX/Subito/Immobiliare/Idealista, оценивает ремонт по фотографиям через бесплатный Gemini Flash, сохраняет данные в Google Таблицу и отправляет карточки в `@searchrent2356bot`.

---

## Настройка за 5 минут (пошагово)

### Шаг 1. Загрузите проект в GitHub и включите GitHub Pages
1. Создайте репозиторий на GitHub (например, `RentSearch`) и сделайте `git push` (`.env` и `.venv` уже защищены через `.gitignore`).
2. В настройках репозитория: **Settings → Pages → Build and deployment → Source: GitHub Actions**.
3. В разделе **Settings → Secrets and variables → Actions** добавьте секреты:
   - `GEMINI_API_KEY`
   - `TELEGRAM_BOT_TOKEN`
   - `TELEGRAM_CHAT_ID` (`741845719`)
   - `GOOGLE_SHEETS_WEBHOOK_URL`
   - `TELEGRAM_WEBAPP_URL` (ссылка вида `https://<логин>.github.io/<репо>`)
4. Включите Actions во вкладке **Actions** и при необходимости нажмите **Run workflow** на `Scheduled RentSearch Live Scan`.

### Шаг 2. Обновите Google Apps Script (`google_apps_script/code.gs`)
1. Откройте вашу Google Таблицу → **Extensions (Расширения) → Apps Script**.
2. Замените содержимое на актуальный `google_apps_script/code.gs`.
3. Нажмите **Deploy (Начать развертывание) → Manage deployments → ✏️ Edit → New version → Deploy** (доступ: `Anyone`).
4. В редакторе Apps Script запустите один раз функцию `setupRentSearchProperties()` (предварительно вписав туда ваш `TELEGRAM_BOT_TOKEN`, `WEBAPP_URL`, `ADMIN_CHAT_ID` = `"741845719"` и при желании `GITHUB_TOKEN` + `GITHUB_REPO` для кнопки `/check_now`).
5. Запустите функцию `setTelegramWebhook()` — Telegram начнёт мгновенно доставлять сообщения в Apps Script (даже при выключенном ПК!).
6. Запустите `setTelegramMenuButton()` (или локально `python main.py --set-menu-button --webapp-url https://...`) — в чате с `@searchrent2356bot` появится постоянная кнопка открытия Mini App.

> 💡 Чтобы открыть Mini App с привязкой к вашему облачному Google Sheets API, добавьте к `WEBAPP_URL` параметр `?api=<ВАШ_GOOGLE_APPS_SCRIPT_EXEC_URL>`, либо используйте стандартный адрес `https://<логин>.github.io/<репо>/app.html?api=https://script.google.com/macros/s/.../exec`.

---

## Мгновенный переход на Telegram Serverless (`tgcloud`), когда откроется Beta

В проекте уже подготовлен готовый пакет `tgcloud/` (`tgcloud.jsonc`, `tgcloud/schema.js`, `tgcloud/handlers/*`, `tgcloud/endpoints/*`, `tgcloud/tasks/*`):

1. В `@BotFather` откройте `/mybots` → `@searchrent2356bot` → **Serverless** → **CLI Access**, скопируйте токен.
2. В терминале выполните:
   ```bash
   npx tgcloud login
   cp tgcloud/lib/config.example.js tgcloud/lib/config.js
   # впишите ваш SHEETS_WEBHOOK_URL и INGEST_SECRET в tgcloud/lib/config.js
   npx tgcloud migrate
   npx tgcloud push
   ```
3. (Опционально) Удалите старый вебхук или позвольте `tgcloud push` переключить бота на нативный V8-раннер Telegram, и добавьте `TGCLOUD_TOKEN` в GitHub Secrets для автодеплоя через `.github/workflows/deploy-tgcloud.yml`.
