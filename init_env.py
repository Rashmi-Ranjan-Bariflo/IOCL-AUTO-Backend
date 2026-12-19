"""Create local settings once without replacing existing credentials."""
from pathlib import Path
from secrets import token_urlsafe

root = Path(__file__).resolve().parent
defaults = """DJANGO_DEBUG=True
DJANGO_ALLOWED_HOSTS=localhost,127.0.0.1,[::1]

DB_ENGINE=django.db.backends.postgresql
DB_NAME=ioclauto
DB_USER=
DB_PASSWORD=
DB_HOST=
DB_PORT=5432
DB_SSLMODE=require

MQTT_BROKER=
MQTT_PORT=8883
MQTT_TLS=true
MQTT_USER=
MQTT_PASSWORD=
MQTT_CLIENT_ID=
MQTT_TIMEOUT=30
"""
with (root / ".env").open("x") as env:
    env.write(f"DJANGO_SECRET_KEY={token_urlsafe(48)}\n{defaults}")
