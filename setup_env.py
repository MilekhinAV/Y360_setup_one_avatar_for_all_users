from pathlib import Path
from getpass import getpass
import os

path = Path(__file__).resolve().parent / ".env"

if path.exists():
    raise SystemExit(
        ".env уже существует. Перезапись отменена."
    )

org = input("ORG_ID: ").strip()
oauth = getpass("OAUTH_TOKEN: ").strip()

if not org.isdigit() or not oauth:
    raise SystemExit("Некорректные параметры.")

if any(c.isspace() for c in oauth):
    raise SystemExit("Токен не должен содержать пробелы.")

with os.fdopen(
    os.open(
        path,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    ),
    "w",
    encoding="utf-8"
) as f:
    f.write(f"ORG_ID={org}\n")
    f.write(f"OAUTH_TOKEN={oauth}\n")

print(f".env успешно создан: {path}")
