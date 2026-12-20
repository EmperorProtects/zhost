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

- `POST /machines` `{price_zat_hour, base_url, cpus, mem_mb, gpu, viewing_key | self_wallet}` →
  `201 {machine_id, token}`. Токен выдаётся один раз. Без авторизации. Нужно ровно одно из:
  `viewing_key` или `"self_wallet": true` (строго булево). Второй вариант — режим
  собственного кошелька: сервис не хранит ключа и не обращается к кошельку по этой машине.
  Ни того ни другого, либо оба сразу — `400`. Если у сервиса не задан секрет регистрации,
  регистрация с `self_wallet` — `403`.
- `GET /agent/jobs` → `[{deploy_id, port, state, paid_until}]` — все копии этой машины,
  которые не `failed`. Запрос также отмечает машину как находящуюся в сети. Для машины
  в режиме собственного кошелька ответ — объект
  `{jobs: [{deploy_id, port, state, paid_until}], need_addresses}`, где `need_addresses` =
  `max(0, 8 − число свободных адресов пула)`.
- `POST /agent/addresses` `{addresses: ["u1...", ...]}` (1..16 штук) → `200 {accepted}`.
  Только для машин в режиме собственного кошелька (иначе `409`). Адреса — только
  защищённые (`u…`/`z…`, буквы и цифры, до 512 байт), иначе `400`. В пуле не больше 64
  свободных адресов на машину, лишние игнорируются; адрес, уже принадлежащий другой машине
  или стоящий в счёте, не принимается. Из пула счёт берёт самый старый свободный адрес и
  помечает его занятым; пул пуст — машина остаётся без строки в этом счёте; если адреса нет ни у одной машины, счёт
  откладывается до следующего шага (запрос продления отвечает `503 wallet unavailable`).
- `POST /agent/payments`
  `{payments: [{txid, vout, address, amount_zat, memo}]}` (0..200 штук; `txid` — 64
  шестнадцатеричных символа, `vout` ≥ 0, `amount_zat` 1..2100000000000000, `memo` строка до
  512 байт или `null`) → `200 {credited}` — число реально сохранённых записей. Сохраняются только платежи на
  адреса строк счёта этой машины и не больше 64 на адрес, остальное отбрасывается. Только для машин в режиме собственного кошелька
  (иначе `409`). Зачёт тот же, что у `check_payments`, и только по строкам счёта этой же
  машины; повтор того же (`txid`, `vout`) безвреден. Машина может солгать только в ущерб
  себе: выдуманный платёж лишь заставит её работать бесплатно.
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
