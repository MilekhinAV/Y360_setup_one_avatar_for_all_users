#!/usr/bin/env python3

import argparse
import csv
import json
import os
import shlex
import time
import hashlib
import urllib.request
import urllib.error

from datetime import datetime
from pathlib import Path

from export_users import (
    credentials,
    collect,
    write_csv,
    ExportError,
)


BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

AVATAR_API = (
    "https://api360.yandex.net/directory/v1/"
    "org/{org_id}/users/{user_id}/avatar"
)

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

TIMEOUT = 60
MAX_RETRIES = 3
REQUEST_DELAY = 0.3


class AvatarError(Exception):
    pass


def timestamp():
    return datetime.now().strftime(
        "%Y%m%d_%H%M%S_%f"
    )


def load_avatar():
    while True:
        raw = input(
            "\nВведите путь к файлу PNG "
            "(0 — отмена): "
        ).strip()

        if raw == "0":
            return None

        if not raw:
            print("Путь не указан.")
            continue

        # Поддержка обычных путей, кавычек
        # и путей, перетащенных в терминал.
        if os.name != "nt":
            try:
                parts = shlex.split(raw)

                if len(parts) == 1:
                    raw = parts[0]
            except ValueError:
                pass

        raw = raw.strip("\"'")

        try:
            path = Path(raw).expanduser().resolve()

            if not path.is_file():
                print("Файл не найден.")
                continue

            if path.suffix.casefold() != ".png":
                print("Требуется файл PNG.")
                continue

            image = path.read_bytes()

        except (OSError, ValueError) as error:
            print(f"Ошибка чтения файла: {error}")
            continue

        if (
            len(image) < 33
            or not image.startswith(PNG_SIGNATURE)
            or image[12:16] != b"IHDR"
        ):
            print("Файл не похож на корректный PNG.")
            continue

        width = int.from_bytes(
            image[16:20], "big"
        )

        height = int.from_bytes(
            image[20:24], "big"
        )

        if width == 0 or height == 0:
            print("Некорректный размер изображения.")
            continue

        print("\nИзображение проверено:")
        print(f"Файл: {path}")
        print(f"Размер: {len(image) / 1024:.2f} КБ")
        print(f"Разрешение: {width} x {height}")
        print(
            "SHA256: "
            + hashlib.sha256(image).hexdigest()
        )

        return path, image


def read_selected_users(path, original_rows):
    """Use CSV only as a UID allowlist; retain original API metadata."""
    original = {str(row["id"]): row for row in original_rows}
    selected = []
    seen = set()

    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter=";", strict=True)
            fields = reader.fieldnames or []
            if "id" not in fields or len(fields) != len(set(fields)):
                raise AvatarError("CSV: отсутствует id или повторяются заголовки.")

            for row in reader:
                line = reader.line_num
                if None in row or any(value is None for value in row.values()):
                    raise AvatarError(f"CSV, строка {line}: неверное число столбцов.")

                uid = row["id"].strip()
                if not any(value.strip() for value in row.values()):
                    continue
                if not uid.isascii() or not uid.isdigit() or uid not in original:
                    raise AvatarError(f"CSV, строка {line}: UID отсутствует в исходной выгрузке или повреждён.")
                if uid in seen:
                    raise AvatarError(f"CSV, строка {line}: повторный UID {uid}.")

                seen.add(uid)
                selected.append(original[uid])
    except (OSError, UnicodeError, csv.Error) as error:
        raise AvatarError(f"Не удалось прочитать CSV: {error}") from error

    return selected


def filter_users(rows):
    eligible = []
    skipped = []

    for row in rows:
        uid = str(row.get("id") or "").strip()

        if not uid.isdigit():
            reason = "Некорректный UID"

        elif row.get("isRobot") is True:
            reason = "Робот"

        elif row.get("isDismissed") is True:
            reason = "Уволенный сотрудник"

        elif row.get("isEnabled") is False:
            reason = "Отключенный сотрудник"

        else:
            eligible.append(row)
            continue

        skipped.append((row, reason))

    return eligible, skipped


def full_name(row):
    return " ".join(
        str(row.get(field) or "")
        for field in (
            "name.last",
            "name.first",
            "name.middle",
        )
    ).strip()


def select_test_user(users):
    print("\nДоступные пользователи:")

    for row in users[:20]:
        print(
            f"{row.get('id')} | "
            f"{row.get('email', '')} | "
            f"{full_name(row)}"
        )

    if len(users) > 20:
        print(
            "Показаны первые 20 пользователей. "
            "Полный список находится в CSV."
        )

    while True:
        uid = input(
            "\nВведите UID тестового "
            "пользователя (0 — отмена): "
        ).strip()

        if uid == "0":
            return None

        for row in users:
            if str(row.get("id")) == uid:
                return row

        print("UID не найден среди доступных пользователей.")


class NoRedirect(urllib.request.HTTPRedirectHandler):

    def redirect_request(
        self, req, fp, code, msg, headers, newurl
    ):
        return None


OPENER = urllib.request.build_opener(NoRedirect())


def upload_avatar(token, org, uid, image):
    url = AVATAR_API.format(
        org_id=org,
        user_id=uid,
    )

    for attempt in range(MAX_RETRIES + 1):
        request = urllib.request.Request(
            url,
            data=image,
            method="PUT",
            headers={
                "Authorization": f"OAuth {token}",
                "Content-Type": "image/png",
                "Accept": "application/json",
            },
        )

        try:
            with OPENER.open(
                request,
                timeout=TIMEOUT,
            ) as response:
                status = response.status
                body = response.read()

            if status != 200:
                return (
                    "UNCONFIRMED",
                    status,
                    "",
                    "Неожиданный HTTP-статус",
                )

            try:
                result = json.loads(body)
            except (ValueError, UnicodeError):
                return (
                    "UNCONFIRMED",
                    status,
                    "",
                    "Некорректный JSON ответа",
                )

            avatar_url = (
                result.get("url")
                if isinstance(result, dict)
                else None
            )

            if not isinstance(avatar_url, str) or not avatar_url:
                return (
                    "UNCONFIRMED",
                    status,
                    "",
                    "API не вернул URL аватара",
                )

            return (
                "SUCCESS",
                status,
                avatar_url,
                "",
            )

        except urllib.error.HTTPError as error:
            status = error.code
            body = error.read().decode(
                "utf-8",
                errors="replace",
            )

            retry_after = error.headers.get(
                "Retry-After", ""
            )

            error.close()

            if status == 429 and attempt < MAX_RETRIES:
                delay = 2 ** (attempt + 1)

                if retry_after.isdigit():
                    delay = max(
                        delay,
                        int(retry_after),
                    )

                print(
                    f"\nHTTP {status}. "
                    f"Повтор через {delay} сек."
                )

                time.sleep(delay)
                continue

            try:
                result = json.loads(body)

                message = (
                    result.get("message", body)
                    if isinstance(result, dict)
                    else body
                )

            except ValueError:
                message = body

            message = str(message)[:1000]
            message = message.replace(token, "[REDACTED]")

            return (
                "UNCONFIRMED" if status >= 500 else "FAILED",
                status,
                "",
                message,
            )

        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
        ):
            return (
                "UNCONFIRMED",
                "",
                "",
                "Сетевая ошибка: результат PUT "
                "не подтвержден",
            )

    return (
        "FAILED",
        "",
        "",
        "Превышено количество попыток",
    )


def run_upload(token, org, selected, image):
    report = BASE_DIR / (
        f"avatar_result_{org}_{timestamp()}.csv"
    )

    counters = {
        "SUCCESS": 0,
        "FAILED": 0,
        "UNCONFIRMED": 0,
        "NOT_SENT": 0,
    }

    total = len(selected)
    stopped = False

    with os.fdopen(
        os.open(
            report,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        ),
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as stream:

        writer = csv.writer(
            stream,
            delimiter=";",
        )

        writer.writerow([
            "uid",
            "email",
            "full_name",
            "previous_avatar_id",
            "status",
            "http_code",
            "avatar_url",
            "error",
            "timestamp",
        ])

        stream.flush()

        def save_result(
            row, status, code="", url="", message=""
        ):
            counters[status] += 1

            writer.writerow([
                row.get("id", ""),
                row.get("email", ""),
                full_name(row),
                row.get("avatarId", ""),
                status,
                code,
                url,
                message,
                datetime.now().isoformat(
                    timespec="seconds"
                ),
            ])

            stream.flush()

        for index, row in enumerate(selected, 1):
            uid = str(row["id"])
            email = row.get("email", "")

            if stopped:
                save_result(
                    row,
                    "NOT_SENT",
                    message="Операция остановлена",
                )
                continue

            print(
                f"[{index}/{total}] {uid} | {email}",
                end=" ... ",
                flush=True,
            )

            try:
                status, code, url, message = upload_avatar(
                    token,
                    org,
                    uid,
                    image,
                )

            except KeyboardInterrupt:
                status = "UNCONFIRMED"
                code = ""
                url = ""
                message = (
                    "Операция прервана оператором"
                )
                stopped = True

            save_result(
                row,
                status,
                code,
                url,
                message,
            )

            if status == "SUCCESS":
                print(f"OK (HTTP {code})")

            else:
                print(
                    f"{status} "
                    f"(HTTP {code or '-'}): {message}"
                )

            # Остановка при системных ошибках
            # и неопределенном результате запроса.
            if (
                status == "UNCONFIRMED"
                or code in (401, 429)
                or (
                    index == 1
                    and status != "SUCCESS"
                )
            ):
                stopped = True
                print(
                    "Дальнейшая загрузка остановлена."
                )

            if not stopped and index < total:
                try:
                    time.sleep(REQUEST_DELAY)
                except KeyboardInterrupt:
                    stopped = True

    print("\n" + "=" * 55)
    print("РЕЗУЛЬТАТ ОПЕРАЦИИ")
    print("=" * 55)

    for status, count in counters.items():
        print(f"{status}: {count}")

    print(f"\nОтчет сохранен: {report}")

    if (
        counters["FAILED"]
        or counters["UNCONFIRMED"]
        or counters["NOT_SENT"]
    ):
        return 1

    return 0


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Яндекс 360: массовая загрузка "
            "аватаров сотрудников"
        )
    )

    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Только экспорт пользователей",
    )

    args = parser.parse_args()

    try:
        token, org = credentials(
            ENV_FILE,
            "dotenv",
        )

        print(f"Организация: {org}")
        print("Получаю пользователей Яндекс 360...")

        rows = collect(
            token,
            org,
            per_page=1000,
            timeout=30,
            retries=3,
        )

        output = BASE_DIR / (
            f"users_{org}_{timestamp()}.csv"
        )

        write_csv(output, rows, ";")

        print(f"Получено пользователей: {len(rows)}")
        print(f"CSV сохранен: {output}")

        if args.export_only:
            return 0

        print("\n0 — Завершить работу")
        print("1 — Загрузить аватары")

        if input("Выберите действие: ").strip() != "1":
            return 0

        print("\nОткройте CSV и удалите строки сотрудников,")
        print("которым не нужно обновлять аватар.")
        print(f"Файл: {output}")
        print("Сохраните CSV в UTF-8 с разделителем ';'.")
        print("Не изменяйте UID (столбец id); в Excel импортируйте его как текст.")

        if input("После сохранения нажмите Enter (0 — отмена): ").strip():
            return 0

        selected_rows = read_selected_users(output, rows)
        print(f"Оставлено в CSV: {len(selected_rows)} из {len(rows)}")
        eligible, skipped = filter_users(selected_rows)

        print(f"\nДоступно сотрудников: {len(eligible)}")
        print(f"Пропущено: {len(skipped)}")

        for row, reason in skipped:
            print(
                f"Пропущен UID {row.get('id', '')}: "
                f"{reason}"
            )

        if not eligible:
            print("Нет подходящих пользователей.")
            return 0

        avatar = load_avatar()

        if avatar is None:
            return 0

        path, image = avatar

        print("\nВыберите режим:")
        print("0 — Отмена")
        print("1 — Тест: один пользователь")
        print("2 — Все подходящие пользователи")

        mode = input("Режим работы: ").strip()

        if mode == "0":
            return 0

        if mode == "1":
            user = select_test_user(eligible)

            if user is None:
                return 0

            selected = [user]

        elif mode == "2":
            selected = eligible

        else:
            raise AvatarError(
                "Некорректный режим работы."
            )

        print("\n" + "=" * 55)
        print(f"Организация: {org}")
        print(f"Всего выгружено: {len(rows)}")
        print(f"Оставлено в CSV: {len(selected_rows)}")
        print(f"Пропущено: {len(skipped)}")
        print(f"Будет обновлено: {len(selected)}")
        print(f"Изображение: {path}")

        if len(selected) == 1:
            print(
                f"Пользователь: "
                f"{selected[0].get('email', '')}"
            )
            print(f"UID: {selected[0]['id']}")

        print("=" * 55)

        print(
            "\nВНИМАНИЕ: существующие аватары "
            "выбранных пользователей будут заменены."
        )

        confirm = input(
            f"Обновить {len(selected)} аватаров? "
            "Введите YES: "
        ).strip()

        if confirm != "YES":
            print("Операция отменена.")
            return 0

        return run_upload(
            token,
            org,
            selected,
            image,
        )

    except (ExportError, AvatarError) as error:
        print(f"\nОшибка: {error}")
        return 1

    except KeyboardInterrupt:
        print("\nОперация прервана.")
        return 130

    except EOFError:
        print("\nВвод завершен.")
        return 1

    except (OSError, UnicodeError) as error:
        print(f"\nОшибка: {error}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
