# Контракт: HTTP-интерфейс сервиса

JSON в теле запроса и ответа, кроме загрузки и выдачи архива. Ошибка — код 4xx/5xx и
`{"error": "текст"}`. Сервис не записывает IP-адреса запросов.

## Для заказчика (без авторизации; номер деплоя — секрет заказчика)

- `GET /machines` → `[{id, price_zat_hour, cpus, mem_mb, gpu, online}]`
- `POST /deploys?minutes=N&port=8080`, тело — архив tar.gz до 20 МБ →
  `201 {deploy_id}`. `400`, если нет машин в сети, архив слишком большой или `minutes` < 1.
- `GET /deploys/{id}` →
  `{deploy_id, replicas: [{machine_id, state, url, paid_until, error}],
    invoice: {id, minutes, expires, lines: [{machine_id, address, amount_zat, received_zat}]} | null}`.
  `invoice` равен `null`, пока ни одна машина не собрала приложение. `404` — неизвестный номер.
- `POST /deploys/{id}/invoices` `{minutes}` → `201 {invoice}` — счёт на продление.
- `GET /deploys/{id}/report` →
  `{from, to, machines: [{machine_id, available_seconds, share_zat}]}`

## Для агента (заголовок `Authorization: Bearer <токен>`)

- `POST /machines` `{price_zat_hour, base_url, cpus, mem_mb, gpu, viewing_key}` →
  `201 {machine_id, token}`. Токен выдаётся один раз. Без авторизации.
- `GET /agent/jobs` → `[{deploy_id, port, state, paid_until}]` — все копии этой машины,
  которые не `failed`. Запрос также отмечает машину как находящуюся в сети.
- `GET /agent/deploys/{id}/archive` → архив tar.gz. `404`, если деплой не назначен этой машине.
- `POST /agent/replicas/{deploy_id}` `{state, host_port, error}` → `204`.
  Допустимые состояния от агента: `building`, `ready`, `failed`, `running`, `stopped`.

## Единый адрес приложения (User Story 4, без авторизации)

- `GET /app/{deploy_id}` → `302` с заголовком `Location: <base_url>:<host_port>/` любой копии
  в состоянии `running`, у которой последняя проверка доступности успешна. `503
  {"error": "no replica available"}`, если таких нет; `404` — неизвестный деплой.
  `Location` собирается только из `base_url` машины и порта, без данных запроса.

## Разовая задача на GPU (User Story 5)

Для заказчика (без авторизации; номер задачи — секрет заказчика, он же memo платежа):

- `POST /jobs?max_seconds=N` (1..300, по умолчанию 120), тело — архив tar.gz (те же проверки,
  что у `POST /deploys`) → `201 {job_id}`. Выбирается одна машина в сети с `gpu` = 1, самая
  дешёвая по `price_zat_hour × gpu_power`; нет таких → `400 {"error": "no gpu machines online"}`.
  Копии (`replica`) для задачи не создаются.
- `GET /jobs/{id}` →
  `{job_id, state, machine_id, power, seconds, price_zat_hour, cost_zat, invoice, output}`.
  `cost_zat` = `power × seconds × price_zat_hour / 3600` (вверх), `null`, пока задача не `done`.
  `invoice` — той же формы, что у деплоя, или `null` (счёт появляется фоновым шагом после
  `done`). `output` отдаётся только когда строка счёта оплачена полностью; для `failed` — сразу
  (текст ошибки), счёт не выставляется. `404` — неизвестный номер.

Для агента (`Authorization: Bearer <токен>`):

- `POST /machines` принимает необязательное `gpu_power` (целое 1..1024 при `gpu` = 1, по
  умолчанию 1; при `gpu` = 0 всегда 0). `GET /machines` отдаёт `gpu_power`.
- `GET /agent/gpu-jobs` → `[{job_id, max_seconds}]` — задачи этой машины в `queued`. Отмечает
  машину в сети. Архив — `GET /agent/deploys/{id}/archive` (разрешён и для задач машины).
- `POST /agent/gpu-jobs/{id}` `{state, seconds, output}` → `204`: `running` (из `queued`),
  `done` и `failed` (из `queued` или `running`). При `done` `seconds` — целое 1..max_seconds+60,
  `output` обрезается до 65536 байт, NUL удаляются. Чужая или неизвестная задача — `404`,
  недопустимый переход — `409`. Тело запроса до 1 МБ.

## ZNS-имя машины и ссылка ZIP-321 (задача Zingo, ветка `feature/zns-zip321`)

Для агента:

- `POST /machines` принимает необязательное `zns_name` — имя Zcash Names владельца
  (`kzgpu` или `kzgpu.zcash`; буквы a-z и цифры, 1-63 символа). Сервис спрашивает у
  резолвера ZNS адрес имени (JSON-RPC `resolve`, по умолчанию testnet
  `https://light.zcash.me/zns-testnet`, флаг `--zns-url` / `ZHOST_ZNS_URL`) до создания
  наблюдателя в кошельке. Ответ `201` дополняется `zns_name` (`kzgpu.zcash`) и
  `zns_status: "pending"`. Ошибки: `400 bad zns_name`, `400 zns name not found`,
  `400 zns address not shielded` (имя указывает на прозрачный адрес), `503 zns unavailable`.
  Без `zns_name` поведение прежнее.
- Фоновый шаг `verify_zns` проверяет, что адрес имени выведен из ключа просмотра машины
  (`z_validateaddress` в кошельке-наблюдателе машины, поле `ismine`): `verified` — да;
  `rejected` — кошелёк машины уже выдаёт адреса, прошло 10 минут, а адрес не её.
  Пока статус не `verified`, машина получает новые адреса, как раньше.
- `GET /machines`: у машин, зарегистрированных с именем, есть `zns_name` и
  `zns_status` (`pending` | `verified` | `rejected`).

Для заказчика:

- Машина с `zns_status = verified` получает в каждой строке счёта (деплой, продление,
  задача на GPU) один и тот же адрес своего имени, а не новый адрес. Такая строка в
  `invoice.lines` имеет дополнительное поле `zns_name`.
- В объекте `invoice` (ответы `GET /deploys/{id}`, `POST /deploys/{id}/invoices`,
  `GET /jobs/{id}`) есть `zip321_uri`: ссылка ZIP-321 на остаток всех строк одной
  транзакцией. Для каждой строки с остатком: `address.N`, `amount.N` (ZEC без лишних
  нулей), `memo.N` = номер деплоя в base64url без `=`, `label.N` = `zns_name`, если он
  есть. Один получатель — форма `zcash:<адрес>?amount=…&memo=…&label=…`; несколько —
  `zcash:?address=…&amount=…&memo=…&address.1=…`. `null`, если платить нечего, счёт истёк
  или строк больше 16.
- Зачёт: строка выбирается по адресу выхода и memo = номер деплоя; среди строк с адресом
  имени — самая новая. Для машины с подтверждённым именем выход с memo деплоя засчитывается
  в строку с адресом имени, даже если кошелёк показал адрес выхода другой строкой (zecd
  показывает адрес из одного Orchard-получателя).
