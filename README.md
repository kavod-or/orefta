# Orefta

## Local development

Install Docker with Compose. Run the following commands from the repository root. For a fresh checkout, create the local credentials once using Python 3. Keep the same credentials when restarting an existing database.

```sh
python3 - <<'PY'
import base64
import os
import secrets

with os.fdopen(os.open(".env", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as env:
    env.write(f"DJANGO_SECRET_KEY={secrets.token_urlsafe(48)}\n")
    key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    env.write(f"LINK_DELIVERY_KEY={key}\n")
    env.write("ADMIN_NOTIFICATION_EMAIL=admin@example.org\n")
    env.write(f"POSTGRES_PASSWORD={secrets.token_urlsafe(32)}\n")
PY
```

For an existing installation, add `LINK_DELIVERY_KEY` once to `.env` using the same key generation shown above. Keep this key separate from database backups and stable across restarts. Pending personal links require it for delivery.

Set `ADMIN_NOTIFICATION_EMAIL` in `.env` to the address that receives host cancellation and draw failure alerts. For local testing, use `admin@example.org` with the file backend. The worker sends queued alerts on its next cycle.

See `.env.example` for the required variable names. Start the services, apply migrations and run checks.

```sh
docker compose up --build -d --wait
docker compose exec web python manage.py migrate
docker compose exec web python manage.py check
docker compose exec web python manage.py test
```

Open [Orefta](http://127.0.0.1:8000/). The development server listens on localhost. PostgreSQL uses a named volume and an internal network. Compose starts the worker automatically. It checks immediately and every 30 seconds. Docker restarts it after a crash unless it was deliberately stopped.

Development emails appear in `local-mail/` as files. The image build compiles the German translation catalog. Rebuild after changing code, templates or translations.

Stop the services with `docker compose down`. This preserves the database volume. Start them again with `docker compose up -d --wait`.

## Worker

Use `docker compose logs -f worker` to follow the checks. Use `docker compose stop worker` to pause the worker and `docker compose start worker` to resume. On startup it catches up on missed deadlines and skips completed ones.

### Single worker cycle

Run one cycle using the current time or supply an ISO 8601 timestamp with an explicit offset.

```sh
docker compose exec web python manage.py run_worker
docker compose exec web python manage.py run_worker --at 2027-12-01T18:00:00+01:00
```

The command reports each event's scheduled phase and records each due transition once, oldest first. A completed transition stays complete even if the date changes. The supplied time also applies to database writes, so use a test database for simulated dates. At registration close the worker freezes the eligible registrations and runs the draw. On restart it resumes draws with a saved registration list and no allocation. It also processes queued emails, including host cancellation alerts.

If a draw fails, the worker alerts the admin and retries after 1, 5 and 15 minutes from each preceding failure. After four failures it sends a second alert and stops retries for that event. Once the error is fixed, use the event ID from the alert to queue a new attempt on the next cycle.

```sh
docker compose exec web python manage.py retry_draw 123
```

## Local admin access

Use `http://localhost:8000/admin/` consistently for WebAuthn. The browser binds the keys to this hostname. When deploying to a different HTTPS domain, configure the exact origin and RP ID and enroll the keys again.

Use a dedicated staff account for [Django admin](http://localhost:8000/admin/). On a fresh database, create the account once after migrations. Replace `organizer` with the chosen username in both commands. The first command creates an account with no usable password.

```sh
docker compose exec web python manage.py shell -c "from django.contrib.auth import get_user_model; get_user_model().objects.create_user(username='organizer', is_staff=True)"
docker compose exec web python manage.py changepassword organizer
```

For an existing account, run only the second command. Set the password at the interactive prompt. The account has no user or group management permissions. Grant the organizer permission to view, add and edit celebrations and read failed emails after migrations. Replace `organizer` with the staff username.

```sh
docker compose exec web python manage.py shell -c "from django.contrib.auth import get_user_model; from django.contrib.auth.models import Permission; user = get_user_model().objects.get(username='organizer', is_staff=True); user.user_permissions.add(*Permission.objects.filter(content_type__app_label='events', codename__in=['view_event', 'add_event', 'change_event', 'view_emailjob']))"
```

The [failed emails list](http://localhost:8000/admin/events/emailjob/) is read-only and excludes pending and sent jobs.

Open [Celebrations](http://localhost:8000/admin/events/event/) after signing in with a security key. Dates are shown in the celebration's time zone. Changing only the zone preserves the scheduled instants. Any dates edited in the same submission use the selected zone.


### Register WebAuthn credentials

1. Set the account password as described above. Sign in at [localhost](http://localhost:8000/admin/) with that password.
2. Run `docker compose exec web python manage.py admin_keys organizer --enroll` locally. Replace `organizer` with the staff username. Enter the single-use code in the browser within ten minutes and select the registration button. Choose a method in the browser prompt. Depending on the browser and device, this may include a security key, a local passkey or a nearby phone via QR code.
3. Choose “Weiteren Schlüssel registrieren” and repeat with a fresh code for each additional credential. Each new code replaces any unused one.
4. Test each credential separately. Each login requires the password and one registered credential.

List registrations by ID and creation time with `docker compose exec web python manage.py admin_keys organizer`. To remove one local test registration, run `docker compose exec web python manage.py admin_keys organizer --delete KEY_ID`, substituting the numeric ID. This revokes admin access for sessions verified with that key. The command affects only Orefta's local database. Remove any saved passkey separately from its device or password manager. Removing the last key requires a new enrollment before the next admin login.
