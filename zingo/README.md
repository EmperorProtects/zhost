# Часть A: проверка получателя в Zingo PC (патч)

Здесь лежит изменение для кошелька **Zingo PC** (репозиторий `zingolabs/zingo-pc`): один
коммит в виде патча `0001-feat-send-check-who-a-payment-goes-to-by-Zcash-Names.patch`.
Код zhost этот патч не трогает. Он хранится здесь, чтобы всё для слияния было в одной ветке.

Патч сделан поверх коммита `c784cc4` ветки `main` репозитория zingo-pc
(«Merge pull request #537 from zingolabs/chore/pin-zingolib-a71bd053d»).

## Что делает

Перед отправкой Zingo проверяет по Zcash Names (ZNS), кому принадлежит адрес получателя.
Это работает и для адреса, вставленного руками, и для ссылки ZIP-321 из zhost.

1. **Обратный поиск.** Zingo спрашивает у ZNS, какие имена указывают на этот адрес.
2. **Проверка в обе стороны.** Каждое найденное имя ищется обычным (прямым) поиском. Имя
   засчитывается, только если прямой поиск вернул тот же адрес. Индексатору на слово не верим.
3. **Подмена.** Если в ссылке `label` = `kzgpu.zcash`, а у адреса такого имени нет, Zingo
   показывает красный блок «в запросе kzgpu.zcash, а адрес принадлежит Y / никому».
   Кнопка отправки выключена, пока пользователь сам не отметит «я проверил, всё равно платить».
4. **Профиль Zcash.me.** Для подтверждённого имени показывается «Zcash.me: address verified»
   и отображаемое имя. Это происходит, только если в профиле тот же адрес.
5. **Несколько получателей** (счёт zhost платит нескольким машинам): над списком появляется
   строка-итог «3 recipients: ✅ 2 verified by name, ❔ 1 unknown».
6. **История.** Исходящие платежи на адреса, которых нет в контактах, подписаны
   подтверждённым ZNS-именем. Имя контакта важнее ZNS-имени.

| Пункт задачи | Файлы |
|---|---|
| A1: каналы IPC `zns:reverse`, `zcashme:lookup` | `public/electron.js`, `public/preload.js` |
| A2: логика и тесты | `src/utils/recipientCheck.ts`, `src/utils/recipientCheck.test.ts` |
| A3: интерфейс отправки | `src/components/send/components/RecipientCheck.tsx` (+ тест), `ToAddrBox.tsx`, `Send.tsx` |
| A4: имена в истории | `src/components/history/History.tsx` (+ тест в `History.test.tsx`) |
| A5 (Nym) | не делалось |

Почему обратный поиск сделан запросом JSON-RPC, а не через SDK: в `zcashname-sdk` 0.12,
который стоит в Zingo, метода `reverseLookup` нет. Код делает тот же запрос
`reverse_lookup` к тем же серверам, что и SDK. Когда SDK обновят и метод появится,
код сам возьмёт метод SDK.

## Как применить

Всё ниже выполняется в **обычном терминале на вашем компьютере** (PowerShell, Git Bash
или терминал macOS/Linux). Сервер не нужен.

1. Перейдите в папку, **рядом** с которой лежит `zhost` (например, рабочий стол):

   ```
   cd путь/к/папке/где/лежит/zhost
   ```

2. Скачайте Zingo PC и перейдите в его папку:

   ```
   git clone https://github.com/zingolabs/zingo-pc.git
   cd zingo-pc
   ```

3. Создайте ветку от того коммита, на котором делался патч, и примените патч:

   ```
   git switch -c feature/zns-recipient-verify c784cc4
   git am ../zhost/zingo/0001-feat-send-check-who-a-payment-goes-to-by-Zcash-Names.patch
   ```

   `git am` создаёт обычный коммит с описанием. Если `main` в zingo-pc ушёл вперёд и патч
   не встаёт, примените его на `c784cc4` (как выше), а затем перенесите ветку командой
   `git rebase main`.

## Как проверить тестами

В том же терминале, в папке `zingo-pc`:

1. Установите пакеты. Нужен Node.js. Yarn ставить не нужно: команда скачает его сама.

   ```
   npx yarn@1.22.22 install --frozen-lockfile --ignore-scripts
   ```

2. Создайте файл-заглушку для ключа обмена. Без него тесты экрана отправки не запускаются.
   Файл в `.gitignore`, в коммит не попадёт.

   ```
   node scripts/generate-swapkit-secrets.js
   ```

3. Запустите тесты.

   В PowerShell:

   ```
   $env:CI = "true"; node scripts/test.js --watchAll=false src/utils/recipientCheck src/components/send src/components/history
   ```

   В Git Bash, macOS или Linux:

   ```
   CI=true node scripts/test.js --watchAll=false src/utils/recipientCheck src/components/send src/components/history
   ```

   Ожидается: `Test Suites: 14 passed`, `Tests: 330 passed`.

Весь набор (`node scripts/test.js --watchAll=false` без путей): 2167 тестов проходят.
Набор `src/utils/uris.test.js` запускается только после сборки Rust-модуля `native.node`
(см. ниже). После сборки проходит и он: все 178 наборов зелёные.

## Что проверено вживую, а что нет

- **Проверено.** Новые обработчики из `public/electron.js` я запускал вне Electron,
  с настоящими запросами:
  - основная сеть ZNS: имя → адрес → обратный поиск вернул то же имя;
  - testnet ZNS: то же для имени из публичного списка;
  - Zcash.me: существующий профиль, несуществующее имя (`not-found`), имя с недопустимыми
    символами (`invalid-name`).
- **Собрано и запущено.** Приложение с патчем собрано на Windows 11 и запущено (`yarn start`)
  без ошибок. Экран отправки глазами проверяется по шагам из «Демо для видео».

## Как собрать само приложение

Zingo состоит из окна на JavaScript (Electron) и движка кошелька на Rust (zingolib). Движок
компилируется в файл `src/native.node`, через него окно с ним и работает. Все команды
выполняются в **PowerShell на вашем компьютере**, в папке `zingo-pc`.

1. Нужны программы:
   - Node.js;
   - **Rust 1.94 или новее** (1.93 не подходит: библиотека `sqlx` требует 1.94). Обновление:
     `rustup update stable`;
   - **CMake**: `winget install --id Kitware.CMake -e`, затем откройте новое окно PowerShell;
   - **Yarn**: `npm install -g yarn`;
   - Windows: Visual Studio с компонентом «Разработка классических приложений на C++».
   protoc не нужен.
2. Нужно 5–10 ГБ свободного места. Если папка лежит в OneDrive, на время сборки
   приостановите синхронизацию или вынесите файлы сборки Rust из OneDrive:
   `$env:CARGO_TARGET_DIR = "C:\zingo-target"` (в том же окне, перед `yarn build`).
3. Установка с разрешёнными скриптами: `yarn setup`.
4. Сборка: `yarn build`. В первый раз Rust собирается около 10 минут, весь шаг примерно 11.
5. Запуск: `yarn start`. Откроется окно Zingo. Окно PowerShell не закрывайте, пока
   приложение работает.

## Демо для видео

1. Машина zhost с подтверждённым ZNS-именем (`agent.py register ... --zns-name ...`, затем
   ждать `zns_status: verified`). Клиент печатает
   `Оплатить в Zingo: zcash:...`, в ссылке есть `label=<имя>.zcash`.
2. Откройте ссылку в Zingo (testnet): у строки зелёный значок с именем.
3. Подмена: в той же ссылке замените адрес машины (он стоит сразу после `zcash:` или после
   `address=`) на другой адрес testnet и откройте снова.
   Появится красный блок, и Send не нажмётся, пока не поставить галочку.
4. Машина без имени: серая строка «Recipient not found in Zcash Names».

Без zhost можно проверить на чужом публичном имени testnet. Кошелёк должен быть в testnet:
вставьте ссылку в поле получателя на экране Send.

- Зелёный значок:
  `zcash:utest1ht8rwfa5jrac5j3yth40n64wlfhm45xnyxhnfgtxv2a6cz2yd3k0cpsupj83qael3zhm7avqtjcrrxkcm378p6xfd5jqav2hzs9d67sc?amount=0.0001&label=almatymeetup.zcash`
- Красный блок о подмене (тот же адрес, чужое имя в `label`):
  `zcash:utest1ht8rwfa5jrac5j3yth40n64wlfhm45xnyxhnfgtxv2a6cz2yd3k0cpsupj83qael3zhm7avqtjcrrxkcm378p6xfd5jqav2hzs9d67sc?amount=0.0001&label=kzgpu.zcash`
