# POS API — Kumurska

## 1. Назначение

POS API позволяет кассовой системе идентифицировать клиента Kumurska по одноразовому QR-коду и получить информацию о его программе лояльности.

**Base path:** `/api/v1/pos`

## 2. Endpoint

`POST /api/v1/pos/identify`

**Content-Type:** `application/json`

### Request body

```json
{
  "qr_token": "JWT_QR_TOKEN"
}
```

- `qr_token` — обязательный JWT-токен клиента.
- Допустимая длина: от 1 до 4096 символов.

### Response — 200 OK

```json
{
  "client_id": "00000000-0000-0000-0000-000000000000",
  "masked_name": "Айгерим С.",
  "loyalty_level": "Gold",
  "cashback_percent": "5.00",
  "balance": 1200,
  "redeemable_points": 1200
}
```

| Поле | Тип | Описание |
|---|---|---|
| `client_id` | UUID | Идентификатор бонусного аккаунта |
| `masked_name` | string | Маскированное имя клиента |
| `loyalty_level` | string | Название уровня лояльности |
| `cashback_percent` | decimal | Процент кешбэка |
| `balance` | integer | Баланс бонусных баллов |
| `redeemable_points` | integer | Количество доступных для списания баллов |

Номер телефона и полная дата рождения не возвращаются.

## 3. POS Authentication

Каждый запрос должен содержать четыре обязательных заголовка:

| Header | Описание |
|---|---|
| `X-Api-Key` | API-ключ магазина |
| `X-Timestamp` | Unix timestamp в секундах |
| `X-Nonce` | Уникальный идентификатор запроса |
| `X-Signature` | HMAC-SHA256 подпись |

API key привязан к магазину. Секрет магазина хранится на сервере в зашифрованном виде.

Ограничения длины заголовков:

- `X-Api-Key` — максимум 64 символа.
- `X-Nonce` — от 1 до 128 символов.
- `X-Timestamp` — от 1 до 12 ASCII-цифр.
- `X-Signature` — ровно 64 символа в lowercase hexadecimal.

### Timestamp

Timestamp передаётся в Unix-времени (секунды). Допустимое отклонение от времени сервера — не более 300 секунд в обе стороны.

### Nonce

Nonce должен быть уникальным для каждого запроса в пределах магазина.

Повторный nonce отклоняется. Сервер хранит nonce в Redis в течение 600 секунд.

### Signature

Используется HMAC-SHA256.

Сначала вычисляется SHA-256 от исходного тела HTTP-запроса. Результат представляется в lowercase hexadecimal.

Затем формируется canonical string:

```text
METHOD
PATH
TIMESTAMP
NONCE
SHA256_BODY
```

Правила:

- `METHOD` — HTTP-метод в верхнем регистре.
- `PATH` — исходный URL path вместе с query string, если он есть. Используется исходный путь запроса без повторного URL-кодирования.
- `TIMESTAMP` — значение заголовка `X-Timestamp`.
- `NONCE` — значение заголовка `X-Nonce`.
- `SHA256_BODY` — SHA-256 от исходных байтов тела в lowercase hex.
- Между частями используется `\n`.
- В конце строки нет дополнительного переноса строки.
- Строка кодируется в UTF-8.

Подпись вычисляется следующим образом:

```text
HMAC-SHA256(secret, canonical_string)
```

Результат передаётся в `X-Signature` в lowercase hexadecimal.

Важно: подписывать нужно именно те байты тела, которые будут отправлены. Изменение тела после вычисления подписи приведёт к ошибке авторизации.

### Python example

```python
import hashlib
import hmac
import json
import time
import uuid

method = "POST"
path = "/api/v1/pos/identify"
timestamp = str(int(time.time()))
nonce = uuid.uuid4().hex

body = json.dumps(
    {"qr_token": "JWT_QR_TOKEN"},
    separators=(",", ":"),
).encode("utf-8")

body_hash = hashlib.sha256(body).hexdigest()

canonical_string = "\n".join(
    [
        method,
        path,
        timestamp,
        nonce,
        body_hash,
    ]
)

signature = hmac.new(
    POS_SECRET.encode("utf-8"),
    canonical_string.encode("utf-8"),
    hashlib.sha256,
).hexdigest()

headers = {
    "Content-Type": "application/json",
    "X-Api-Key": POS_API_KEY,
    "X-Timestamp": timestamp,
    "X-Nonce": nonce,
    "X-Signature": signature,
}
```

`POS_SECRET` и `POS_API_KEY` должны быть получены от администратора интеграции и храниться в защищённом месте.

**Важно:** отправлять нужно именно те байты `body`, по которым вычислен `body_hash`. Нельзя сериализовать JSON заново после создания подписи.

## 4. QR token

QR-токен выдаётся авторизованному клиенту через endpoint:

`GET /api/v1/loyalty/qr`

Токен подписывается алгоритмом HS256.

В токене содержатся:

- `sub` — ID бонусного аккаунта;
- `type` — тип токена `loyalty_qr`;
- `iat` — время создания;
- `exp` — время истечения;
- `jti` — уникальный идентификатор токена.

Срок действия задаётся настройкой `QR_TTL_SECONDS`. Значение по умолчанию — 60 секунд.

QR-токен одноразовый. Повторное использование отклоняется.

Одноразовость QR-токена обеспечивается Redis. Если Redis временно недоступен, API возвращает `503 POS_SERVICE_UNAVAILABLE`, а идентификация не завершается успешно.

После проверки подписи и срока действия токен атомарно помечается использованным в Redis до загрузки данных клиента. Поэтому при ответе `404 CLIENT_NOT_FOUND` токен также считается использованным, и клиенту потребуется получить новый QR-код.

## 5. Error responses

| HTTP status | Error code | Описание |
|---:|---|---|
| 401 | `INVALID_POS_AUTH` | Недействительные учётные данные POS |
| 401 | `INVALID_QR` | QR-код недействителен или срок его действия истёк |
| 404 | `CLIENT_NOT_FOUND` | Клиент не найден, бонусный аккаунт закрыт либо учётная запись заблокирована или удалена |
| 409 | `QR_ALREADY_USED` | QR-код уже использован либо истёк к моменту атомарного потребления в Redis |
| 422 | `VALIDATION_ERROR` | Некорректное тело запроса или параметры |
| 503 | `POS_SERVICE_UNAVAILABLE` | Временно недоступен сервис проверки POS-запросов |

Все ошибки возвращаются в стандартном формате API Kumurska:

```json id="7p5o0a"
{
  "error": {
    "code": "INVALID_QR",
    "message": "QR-код недействителен или срок его действия истёк",
    "details": null
  }
}
```

## 6. Terminal identification and audit

`X-Terminal-Id` может передаваться для идентификации кассового терминала в журнале аудита.

Этот заголовок не участвует в формировании HMAC-подписи и не заменяет API key магазина.

POS-запросы журналируются. В журнал не должны попадать API secrets, QR-токены и персональные данные клиента.

`X-Terminal-Id` необязателен. Максимальная длина — 100 символов. Значение обрезается по краям пробелов; пустое значение, значение длиннее 100 символов или содержащее непечатаемые символы не сохраняется в журнале аудита.

## 7. Security notes

- Храните API secret в защищённом хранилище кассовой системы.
- Не передавайте API secret в HTTP-запросах.
- Используйте HTTPS.
- Генерируйте новый nonce для каждого запроса.
- Синхронизируйте системное время кассового сервера.
- Не повторяйте запрос с тем же nonce.
- Не сохраняйте QR-токены после завершения операции.