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
