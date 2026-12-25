# Orefta

## Local development

Install Docker with Compose. Run the following commands from the repository root. For a fresh checkout, create the local credentials once using Python 3. Keep the same credentials when restarting an existing database.

```sh
python3 - <<'PY'
import os
import secrets

with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as env:
    env.write(f"DJANGO_SECRET_KEY={secrets.token_urlsafe(48)}\n")
    env.write(f"POSTGRES_PASSWORD={secrets.token_urlsafe(32)}\n")
PY
```

See `.env.example` for the required variable names. Start the services, apply migrations and run checks.

```sh
docker compose up --build -d --wait
docker compose exec web python manage.py migrate
docker compose exec web python manage.py check
docker compose exec web python manage.py test
```

Open [Orefta](http://127.0.0.1:8000/). The development server listens on localhost. PostgreSQL uses a named volume and an internal network. The worker profile stays disabled until the scheduled work command is implemented.

Development emails appear in `local-mail/` as files. The image build compiles the German translation catalog. Rebuild after changing code, templates or translations.

Stop the services with `docker compose down`. This preserves the database volume. Start them again with `docker compose up -d --wait`.

## Local admin access

Use a dedicated staff account for [Django admin](http://127.0.0.1:8000/admin/). On a fresh database, create the account once after migrations. Replace `organizer` with the chosen username in both commands. The first command creates an account with no usable password.

```sh
docker compose exec web python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='organizer', is_staff=True)"
docker compose exec web python manage.py changepassword organizer
```

For an existing account, run only the second command. Set the password at the interactive prompt. The account has no user or group management permissions. Event permissions will be added when the event admin is registered.
