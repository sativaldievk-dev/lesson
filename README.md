# Django Email Auth API

Учебный Django REST API с кастомным пользователем, входом по email, JWT и Swagger UI.

## Запуск через Docker Compose

Создайте локальный файл настроек и задайте свой `SECRET_KEY` (и, если нужны Google OAuth, OAuth credentials):

```bash
cp .env.example .env
python -c 'from pathlib import Path; from secrets import token_urlsafe; p=Path(".env"); lines=p.read_text().splitlines(); p.write_text("\n".join("SECRET_KEY="+token_urlsafe(48) if line.startswith("SECRET_KEY=") else line for line in lines)+"\n")'
```

Соберите образы и запустите Django, PostgreSQL, Redis, Celery Worker, Celery Beat и Mailpit:

```bash
docker compose up --build -d
docker compose ps
docker compose logs -f web celery_worker celery_beat
```

API доступно по адресу `http://localhost:8000`, интерфейс Mailpit — `http://localhost:8025`. Django выполняет
миграции при запуске и использует Docker-имена сервисов `db`, `redis` и `mailpit`. Остановить контейнеры можно
командой `docker compose down`; данные PostgreSQL и Redis сохраняются в именованных volumes.

## Локальная установка без Docker

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp .env.example .env
python -c 'from pathlib import Path; from secrets import token_urlsafe; p=Path(".env"); lines=p.read_text().splitlines(); p.write_text("\n".join("SECRET_KEY="+token_urlsafe(48) if line.startswith("SECRET_KEY=") else line for line in lines)+"\n")'
```

`.env.example` содержит адреса сервисов для Docker Compose. Для запуска Django прямо на компьютере замените в
`.env` значения на локальные:

```dotenv
DATABASE_ENGINE=django.db.backends.sqlite3
DATABASE_NAME=db.sqlite3
REDIS_URL=redis://127.0.0.1:6379/0
CELERY_BROKER_URL=redis://127.0.0.1:6379/0
CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0
EMAIL_BACKEND=django.core.mail.backends.console.EmailBackend
EMAIL_HOST=localhost
EMAIL_PORT=25
```

Для локального запуска сначала запустите Redis. На macOS можно установить и включить его через Homebrew:

```bash
brew install redis
brew services start redis
```

Для локального запуска Redis отдельно можно использовать Docker:

```bash
docker run --name lesson-redis -p 6379:6379 -d redis:7-alpine
```

После запуска Redis примените миграции:

```bash
python manage.py migrate
```

В Docker Compose приложение использует Redis-сервис `redis` и отправляет письма в Mailpit. При локальной регистрации
код показывается в консоли Django через console email backend. Для отправки настоящих писем задайте `EMAIL_BACKEND`,
`EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_USE_TLS` или `EMAIL_USE_SSL`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD` и
`DEFAULT_FROM_EMAIL` в `.env`. Пароль SMTP храните только в `.env`; этот файл уже исключен из Git.

Celery использует `REDIS_URL` как брокер и хранилище результатов (ключи Celery имеют отдельные префиксы).
В обычном локальном запуске откройте отдельные терминалы для worker и beat:

```bash
celery -A config worker --loglevel=INFO
celery -A config beat --loglevel=INFO
```

`POST /api/notifications/` с JWT ставит сохранение уведомления текущего пользователя в очередь; тело запроса:
`{"message": "Ваш заказ обработан."}`. Beat запускает очистку просроченных кодов регистрации каждый день в 00:00
по часовому поясу проекта (`Asia/Bishkek`). Redis уже удаляет коды по TTL 300 секунд, а задача Beat служит
дополнительной проверкой ключей на границе срока действия.

Локальная регистрация создает неактивную учетную запись и отправляет одноразовый код на email. Подтвердите адрес
запросом `POST /api/register/confirm/` с `email` и `code`; код хранится только в Redis и истекает через 5 минут.
После подтверждения доступны обычный вход и получение JWT.

Затем создайте администратора и запустите приложение:

```bash
python manage.py createsuperuser
python manage.py runserver
```

При создании суперпользователя Django запросит `email` и обязательный `phone_number` формата `+996XXXXXXXXX`.

## API

- `GET /login/` — страница локального входа с кнопкой «Войти через Google».
- `POST /api/register/` — регистрация; `phone_number` и `birthdate` можно пропустить.
  Дата рождения задается как `YYYY-MM-DD`.
- `POST /api/register/confirm/` — подтверждение email-кодом из письма (`email`, `code`).
- Для обычной регистрации `registration_source` имеет значение `local`; имя и фамилию можно посмотреть в данных пользователя.
- `POST /api/login/` — вход по email и паролю; возвращает access и refresh JWT.
- `GET /api/google/login/` — получить URL для начала входа через Google.
- `GET /api/google/callback/` — OAuth callback; после проверки Google возвращает access и refresh JWT.
- `POST /api/token/` — получение стандартной пары Simple JWT.
- `POST /api/token/refresh/` — получение нового access JWT.
- `GET /api/me/` — данные вошедшего пользователя (нужен `Authorization: Bearer <access>`).
- `POST /api/notifications/` — асинхронно сохранить уведомление для текущего пользователя (нужен JWT).
- `GET /api/schema/` — OpenAPI-схема.
- `GET /api/docs/` — Swagger UI.
- `POST /api/products/` — создание продукта с access JWT; дата рождения в токене должна
  подтверждать возраст 18 лет или старше.
- `/admin/` — Django Admin.

Номер телефона задается только в формате E.164 `+996` и ровно 9 цифр после кода страны, например `+996555123456`. Для обычного пользователя поле необязательно; для суперпользователя оно обязательно.

## Настройка Google OAuth 2.0

OAuth реализован HTTP-запросами стандартной библиотеки Python. Библиотеки OAuth в проекте не используются. До настройки Google вход локально остается доступен.

1. Откройте [Google Cloud Console](https://console.cloud.google.com/), выберите проект или создайте новый.
2. В разделе **Google Auth Platform** заполните сведения о приложении и настройте аудиторию. Для режима тестирования добавьте тестовых пользователей; укажите базовые OpenID Connect scopes `openid`, `email` и `profile`.
3. Откройте страницу **Clients** в Google Auth Platform, создайте OAuth client ID типа **Web application**.
4. В **Authorized redirect URIs** добавьте этот точный адрес для текущего локального запуска:

   ```text
   http://localhost:8000/api/google/callback/
   ```

   Он должен совпадать с `GOOGLE_OAUTH_REDIRECT_URI` в `.env`, включая протокол, порт, путь и завершающий `/`. Если меняете локальный host или порт, замените URI одновременно в Google Cloud Console и `.env`. Для рабочего сайта используйте HTTPS URL вашего сайта.
5. Скопируйте **Client ID** и **Client Secret** из созданного OAuth client в локальный `.env` (он исключен из Git). Откройте `.env.example`, скопируйте три строки `GOOGLE_OAUTH_*` в `.env` и вставьте значения Client ID и Client Secret:

   ```dotenv
   GOOGLE_OAUTH_CLIENT_ID=значение Client ID
   GOOGLE_OAUTH_CLIENT_SECRET=значение Client Secret
   GOOGLE_OAUTH_REDIRECT_URI=http://localhost:8000/api/google/callback/
   ```

   Не вставляйте секреты в `.env.example`, код, Git или публичные логи. В Google Cloud Console и `.env` адрес callback должен совпадать полностью.
6. Запустите сервер и откройте `http://localhost:8000/login/`, затем нажмите **Войти через Google**. Страница откроет Google, после согласия браузер вернется на callback, который выдаст JWT.

Поток использует одноразовые `state` и PKCE verifier (OAuth-сессия действует 10 минут), проверяет RS256 подпись ID token по публичным ключам Google, затем проверяет `nonce`, аудиторию, издателя и время действия токена. `sub` и подтвержденный email сверяются с UserInfo. Локальная учетная запись с тем же email автоматически не связывается с Google. Подробнее: [настройка OAuth для web server](https://developers.google.com/identity/protocols/oauth2/web-server) и [OpenID Connect](https://developers.google.com/identity/openid-connect/reference).

Проверки проекта:

```bash
python manage.py check
python manage.py test
```
