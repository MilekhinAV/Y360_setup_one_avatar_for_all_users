#!/usr/bin/env python3
"""Export Yandex 360 directory users to CSV; Python 3.10+, stdlib only."""
from __future__ import annotations

import argparse
import csv
import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

API = 'https://api360.yandex.net/directory/v1/org/{org_id}/users'
FIELDS = 'id nickname departmentId email name.first name.last name.middle gender position avatarId about birthday contacts aliases groups externalId isAdmin isRobot isDismissed isEnabled isEnabledUpdatedAt timezone language createdAt updatedAt'.split()


class ExportError(Exception):
    pass


def credentials(path: Path, source: str) -> tuple[str, str]:
    values = {}
    if source == 'dotenv':
        if not path.is_file():
            raise ExportError(f'Нет файла настроек: {path}. Создайте .env или укажите --credentials-source environment.')
        for number, line in enumerate(path.read_text(encoding='utf-8-sig').splitlines(), 1):
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if line.startswith('export '):
                line = line[7:].lstrip()
            if '=' not in line:
                raise ExportError(f'Строка {number} .env: ожидается ИМЯ=значение.')
            key, value = line.split('=', 1)
            value = value.strip()
            if value[:1] in ('"', "'"):
                quote = value[0]
                end = value.find(quote, 1)
                if end < 0 or (value[end+1:].strip() and not value[end+1:].lstrip().startswith('#')):
                    raise ExportError(f'Строка {number} .env: проверьте кавычки.')
                value = value[1:end]
            else:
                value = re.split(r'\s+#', value, maxsplit=1)[0].strip()
            values[key.strip()] = value
    else:
        values = os.environ
    token = values.get('OAUTH_TOKEN', '').strip()
    org = values.get('ORG_ID', '').strip()
    if not token or not org:
        raise ExportError('Укажите OAUTH_TOKEN и ORG_ID в выбранном источнике настроек.')
    if any(c.isspace() for c in token):
        raise ExportError('OAUTH_TOKEN должен содержать только токен, без OAuth/Bearer и пробелов.')
    if not re.fullmatch(r'[0-9]+', org):
        raise ExportError('ORG_ID должен состоять из цифр.')
    return token, org


def request_page(token, org, page, per_page, timeout, retries):
    url = API.format(org_id=org) + '?' + urllib.parse.urlencode({'page': page, 'perPage': per_page})
    for attempt in range(retries + 1):
        request = urllib.request.Request(url, headers={'Authorization': f'OAuth {token}', 'Accept': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                data = json.load(response)
            if not isinstance(data, dict) or not isinstance(data.get('users'), list):
                raise ExportError('Неожиданный формат ответа API: нет списка users.')
            return data
        except urllib.error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in (429, 500, 502, 503, 504) and attempt < retries:
                time.sleep(min(2 ** attempt, 30))
                continue
            messages = {401: 'Не авторизован. Проверьте токен и выбранный источник настроек.',
                        403: 'Нет доступа. Проверьте права токена и роль администратора организации.',
                        404: 'Организация или метод не найдены. Проверьте ORG_ID.'}
            raise ExportError(f'HTTP {code}: ' + messages.get(code, 'Ошибка API.')) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries:
                time.sleep(min(2 ** attempt, 30))
                continue
            raise ExportError('Не удалось подключиться к API. Проверьте сеть, прокси и сертификаты.') from None
        except (ValueError, UnicodeError):
            raise ExportError('API вернул некорректный JSON.') from None


def flatten(record, prefix=''):
    result = {}
    for key, value in record.items():
        name = f'{prefix}.{key}' if prefix else key
        if isinstance(value, dict) and value:
            result.update(flatten(value, name))
        else:
            result[name] = value
    return result


def collect(token, org, per_page, timeout, retries):
    rows, seen = [], set()
    page = 1
    expected_total = None
    while True:
        data = request_page(token, org, page, per_page, timeout, retries)
        batch = data['users']
        total = data.get('total')
        if isinstance(total, int) and total >= 0:
            if expected_total is not None and total != expected_total:
                raise ExportError('Число пользователей изменилось во время выгрузки. Повторите запуск.')
            expected_total = total
        for user in batch:
            if not isinstance(user, dict) or not user.get('id'):
                raise ExportError('API вернул некорректную запись пользователя.')
            uid = str(user['id'])
            if uid in seen:
                raise ExportError('API вернул повторный ID. Повторите выгрузку: список мог измениться.')
            seen.add(uid)
            rows.append(flatten(user))
        pages = data.get('pages')
        if isinstance(pages, int) and pages > 0:
            if page >= pages:
                break
            if not batch:
                raise ExportError('API вернул пустую промежуточную страницу.')
        elif len(batch) < per_page:
            break
        page += 1
    if expected_total is not None and len(rows) != expected_total:
        raise ExportError('Число полученных пользователей не совпадает с total API. Повторите запуск.')
    return rows


def cell(value):
    if value is None:
        return ''
    if isinstance(value, (list, dict, bool)):
        return json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return str(value)


def write_csv(path, rows, delimiter):
    fields = FIELDS + sorted({key for row in rows for key in row} - set(FIELDS))
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8-sig', newline='', dir=path.parent, delete=False) as stream:
            temp = Path(stream.name)
            writer = csv.DictWriter(stream, fieldnames=fields, delimiter=delimiter)
            writer.writeheader()
            for row in rows:
                writer.writerow({key: cell(value) for key, value in row.items()})
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return len(fields)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=Path(__file__).resolve().with_name('.env'))
    parser.add_argument('--credentials-source', choices=('dotenv', 'environment'), default='dotenv')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--delimiter', choices=(';', ','), default=';')
    parser.add_argument('--per-page', type=int, default=1000)
    parser.add_argument('--timeout', type=float, default=30)
    parser.add_argument('--retries', type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.per_page <= 1000 or not 0 <= args.retries <= 10 or not 0 < args.timeout <= 600:
        parser.error('per-page: 1..1000, retries: 0..10, timeout: больше 0 и не более 600.')
    try:
        token, org = credentials(args.env_file, args.credentials_source)
        print(f'Источник настроек: {args.credentials_source}')
        rows = collect(token, org, args.per_page, args.timeout, args.retries)
        output = args.output or Path(__file__).resolve().with_name(f'users_{org}_{datetime.now():%Y%m%d_%H%M%S_%f}.csv')
        columns = write_csv(output, rows, args.delimiter)
        print(f'Выгружено пользователей: {len(rows)}; столбцов: {columns}.')
        print(f'CSV: {output.resolve()}')
        return 0
    except ExportError as exc:
        print(f'Ошибка: {exc}')
        return 1
    except (OSError, UnicodeError):
        print('Ошибка чтения настроек или записи CSV. Проверьте кодировку UTF-8 и доступ к файлам.')
        return 1
    except KeyboardInterrupt:
        print('Выгрузка прервана.')
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
