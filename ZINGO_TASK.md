# Задача (v2): оплата zhost из кошелька Zingo с проверкой получателей по ZNS

> Заменяет предыдущую версию (с кворумом нод). Теперь опираемся на реальный проект тиммейта: https://github.com/EmperorProtects/zhost

## 1. Контекст

**zhost (часть тиммейта).** Хостинг приложений, который оплачивается приватно в ZEC. Заказчик загружает папку с Dockerfile, а приложение собирают и запускают машины других людей (владельцев). Заказчик платит **одной экранированной транзакцией с несколькими получателями**, по одному выходу на машину, а в memo кладёт номер деплоя. Сервис-координатор денег не держит: он видит платежи через viewing keys (UFVK) владельцев. Python stdlib, SQLite, кошелёк `zecd` (testnet).

**Слабое место zhost, которое мы закрываем через Zingo:**
1. Заказчик платит **неизвестным адресам**. В счёте просто длинные `utest1...`, и не видно, кто стоит за машиной.
2. Сейчас платить можно только через CLI zhost (`zhost pay` → `z_sendmany` в `zecd`). Обычный кошелёк не используется.

**Наше решение (челлендж Zingo + Zcash Names):**
- Владелец машины привязывает к ней своё **ZNS-имя** (например, `kzgpu.zcash`).
- zhost отдаёт счёт ссылкой **ZIP-321** (`zcash:?address=...&amount=...&memo=...&address.1=...`), и заказчик оплачивает её **в Zingo**.
- Перед оплатой Zingo **для каждого получателя проверяет**, кто это: обратный поиск ZNS (адрес → имя), затем прямая проверка (имя → тот же адрес), затем профиль Zcash.me (имя, «адрес подтверждён»). Если в ссылке написано «это kzgpu.zcash», а адрес принадлежит другому имени, Zingo показывает предупреждение о подмене.
- В **истории платежей** Zingo вместо адресов показываются имена получателей (обратный поиск).

Это закрывает **три идеи челленджа**: *Profile verification*, *Reverse lookup*, и частично *Message signing / identity verification* (защита от подмены). Если останется время, добавляем *Nym integration*.

---

## 2. Что уже есть в коде (проверено)

### Zingo PC (`github.com/zingolabs/zingo-pc`): Electron + TypeScript, ядро на Rust (zingolib)
- **ZNS уже интегрирован**, но только в прямую сторону (имя → адрес):
  - `src/utils/zns.ts`: `resolveZnsAlias()` в renderer, с кэшем. Сеть renderer'у запрещена (CSP, CORS), поэтому он вызывает IPC.
  - `public/electron.js`, около строки 925: обработчик `ipcMain.handle("zns:resolve", ...)` использует пакет **`zcashname-sdk`** (`new ZNS({network})`, `client.resolveName(name)`), с таймаутом 5 с.
  - `public/preload.js`, около строки 166: белый список IPC-каналов. **Новый канал надо добавить сюда**, иначе renderer его не вызовет.
  - Адресная книга умеет `znsAlias`, а в `src/components/ui/Badge.tsx` уже есть тон `"zns"`.
- **ZIP-321 с несколькими получателями уже поддерживается:** `src/utils/uris.ts` → `parseZcashURITargets()` возвращает массив `ZcashURITarget` (address, amount, memo). Есть окно Pay URI (Ctrl+Shift+P, `src/components/sideBar/components/PayURIModal.tsx`), и приложение принимает `zcash:`-ссылки из системы через IPC (`Sidebar.tsx`).
- Форма отправки: `src/components/send/Send.tsx`, `useSendFlow.ts`, `components/ToAddrBox.tsx`.
- История: `src/components/history/History.tsx`.
- Тесты: рядом с кодом лежат `*.test.ts(x)`, например `src/utils/zns.test.ts` с моком `ipcRenderer`.
- Сейчас Zingo **не** делает обратный поиск и **не** обращается к Zcash.me (проверено grep'ом).

### zcashname-sdk (`github.com/zcashme/zns-resolver`, папка `sdk/typescript`)
- Класс `ZNS`, метод **`reverseLookup(address, limit?, offset?, signal?)`**: все имена, привязанные к unified-адресу (JSON-RPC-метод `reverse_lookup`).
- Есть `buildZip321Uri()` и `parseZip321Uri()`.
- **Проверить**, что версия `^0.12.0` в Zingo уже содержит `reverseLookup`. Если нет, обновить пакет.

### Zcash.me API (по примеру Cake Wallet)
- `GET https://zcash.me/api/lookup/{username}` → JSON. Нам нужны поля `address`, `display_name` (необязательное) и `address_verified` (bool). Cake Wallet для `.zcash`-имён требует `address_verified == true`.
- **Проверить**, есть ли данные для testnet. Если Zcash.me работает только с mainnet, на демо профиль показываем для mainnet-имени или честно пишем это в README.

---

## 3. Мои задачи

### A. В Zingo PC (основная часть, это и есть челлендж)
Форк `zingolabs/zingo-pc` → ветка `feature/zns-recipient-verify`.

**A0. Сборка (сделать первой, параллельно с остальным).**
```bash
git clone https://github.com/<мой-github>/zingo-pc.git && cd zingo-pc
yarn install && yarn build && yarn start
```
Нужны Node 18+ (рекомендуется 22.18.0), Yarn, Rust stable, CMake, protoc. Переключить кошелёк на **testnet**.

**A1. Новые IPC-каналы в main process** (`public/electron.js` + белый список в `public/preload.js`):
- `zns:reverse` `(address, chain)` → `{ ok: true, names: string[] } | { ok: false, reason }`, через `getZnsClient(chain).reverseLookup(address)`. Таймаут как у `zns:resolve`.
- `zcashme:lookup` `(name)` → `{ ok: true, address, displayName, addressVerified } | { ok: false, reason }`, через `GET https://zcash.me/api/lookup/{name}`. Валидировать имя по `/^[a-z0-9]{1,62}$/`, таймаут 5 с, при любой ошибке возвращать `ok:false`, а не падать.
- Входные данные проверять так же строго, как в существующем `zns:resolve`.

**A2. Логика проверки** (`src/utils/recipientCheck.ts` + тесты `recipientCheck.test.ts`):
```ts
type RecipientStatus =
  | { kind: 'verified'; name: string; profile?: { displayName?: string; addressVerified: boolean } }
  | { kind: 'label-mismatch'; claimed: string; actualNames: string[] }  // подмена!
  | { kind: 'unknown' }                                               // имени нет
  | { kind: 'error' };                                                // сеть недоступна

checkRecipient(address: string, chain, claimedLabel?: string): Promise<RecipientStatus>
```
Алгоритм:
1. `zns:reverse(address)` → список имён.
2. Каждое имя проверяем в обратную сторону: `resolveZnsAlias(name, chain, { fresh: true })` должен вернуть **тот же** адрес. Имена без совпадения отбрасываем. Это двусторонняя проверка, чтобы не верить индексатору на слово.
3. Если в ZIP-321 есть `label.N`, похожий на ZNS-имя, а среди проверенных имён его нет → `label-mismatch`.
4. Для проверенного имени запрашиваем `zcashme:lookup(name)`. Профиль показываем, только если `address` из Zcash.me совпадает с адресом получателя.
5. Результаты кэшируем (как в `zns.ts`), чтобы UI не долбил индексатор.

Тесты (с моком `ipcRenderer`, как в `zns.test.ts`): verified; verified + профиль; label-mismatch; unknown; reverse нашёл имя, но прямой резолв вернул другой адрес (→ имя отбрасывается); ошибка сети → error.

**A3. UI в форме отправки** (`ToAddrBox.tsx` / `Send.tsx`). Для каждого получателя:
- ✅ `Badge tone="zns"`: **kzgpu.zcash**, рядом «Zcash.me: адрес подтверждён» и display_name, если есть.
- ⚠️ Красная плашка: «В запросе указано *X*, но адрес принадлежит *Y* / никому». Кнопка Send неактивна, пока пользователь явно не подтвердит.
- ❔ Серая плашка: «Получатель не найден в ZNS».
- Если получателей несколько (счёт zhost), сверху сводка: «2 получателя: ✅ 1, ❔ 1».
- Если пользователь сам ввёл адрес (не имя), проверка тоже срабатывает: сразу видно, кому платишь.

**A4. Имена в истории** (`History.tsx`): для исходящих платежей показывать ZNS-имя получателя (через `zns:reverse` + двустороннюю проверку, с кэшем), а адрес оставить в подсказке.

**A5 (если останется время).** ZNS-запросы через Nym: в сборке уже есть `nym-proxy` и экраны Mixnet, но по условию челленджа в ZingoLib (Rust) нужна поддержка POST. Иначе пишем это в README как *future work*.

### B. Маленький PR в zhost (сделать самому или отдать тиммейту, это ~30–60 мин на Python)
1. `POST /machines` принимает необязательное `zns_name`. Сервис резолвит его через ZNS (JSON-RPC резолвера; эндпоинт взять из `sdk/*/networks` в zns-resolver) и сохраняет UA.
2. Для машины с `zns_name` строка счёта использует **UA этого имени** вместо нового адреса, чтобы в Zingo проверка сошлась точно. Минус: адрес повторяется между счетами. Это нужно написать в README, в таблице «Who sees what».
   - Платёж засчитывается, только если UFVK владельца видит этот выход. Значит, если владелец указал чужое имя, деньги не засчитаются, а это опасно для заказчика. Поэтому при регистрации нужно проверить, что UA имени принадлежит кошельку с этим UFVK (поискать в `zecd` подходящий RPC). Если проверить нечем, пометить в README как ограничение.
3. В ответ `GET /deploys/{id}` добавить `invoice.zip321_uri`: все строки счёта, `memo.N` = номер деплоя (base64url по ZIP-321), `label.N` = `zns_name` машины, если оно есть. Можно взять `buildZip321Uri` из SDK как образец.
4. В `zhost pay` / `status` печатать: «Оплатить в Zingo: zcash:?...» (плюс QR в терминале, если просто).

---

## 4. Подготовка данных для демо (testnet)
- 2 тестовые машины в zhost: у одной есть ZNS-имя, у другой нет.
- Зарегистрировать testnet-имя на https://testnet.zcashnames.com/ для кошелька владельца первой машины (нужны testnet-ZEC из faucet).
- Для сцены «подмена»: отдельная ссылка ZIP-321, где в `label` написано `kzgpu.zcash`, а адрес чужой.

## 5. Сценарий видео (2–3 мин)
1. `zhost deploy ./example` → счёт → ссылка «Оплатить в Zingo».
2. Ссылка открывается в Zingo: 2 получателя, ✅ `kzgpu.zcash` (профиль Zcash.me) и ❔ неизвестный.
3. Оплата одной транзакцией → zhost видит платёж → приложение запущено (`/app/{deploy_id}`).
4. Ссылка с подменённым label → ⚠️, кнопка Send заблокирована.
5. История Zingo: платёж подписан именем `kzgpu.zcash`.

## 6. README (секция про Zingo)
- Проблема → решение → что изменено в Zingo (файлы, IPC-каналы) → как запустить → скриншоты статусов → кто что видит (обратный поиск раскрывает индексатору, какие адреса мы проверяем; закрывается через Nym, это future work) → ссылки на форк и PR.
- Поправить в README zhost название категории: сейчас там написано «Payments, Finance & Commerce», а подаёмся в Developer Tools & Infrastructure + челлендж Zingo.

## 7. Запасной план
Если Zingo не собирается за 1–1,5 часа: `recipientCheck.ts` + тесты + маленькая демо-страница на Electron/Node, которая показывает те же статусы, + diff/патч к `electron.js`, `preload.js`, `ToAddrBox.tsx` в README.

## 8. Порядок работы
1. A0 (сборка) параллельно с A1 + A2 (логика и тесты не требуют запущенного Zingo).
2. A3 (UI в Send): главное для демо.
3. B (PR в zhost) + подготовка testnet-имени.
4. A4 (история).
5. Видео + README. A5 только если осталось время.
