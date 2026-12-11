# Мобильные клиенты Mirrorland

## Выбор сборки

| Цель | Репозиторий и карточка | Артефакт и адреса |
|---|---|---|
| RuStore | `aof-rustore`, карточка 5670079, `com.example.helloandroid` | Подписанный release APK, `GAME_URL=https://apk.lglass.mobi`. |
| Google Play Internal | `aof-play`, Mirrorland, `com.hitmakers.mmo.rpg.mirrorland` | Подписанный staging AAB. RU — release.zazer.fun, FOREIGN — en.lgtest.fun. |
| Google Play production | Та же карточка | Отдельный release AAB. RU — zazer.mobi, FOREIGN — mirland.mobi. |
| TestFlight / App Store | `aof-apple`, схема `aof`, Mirrorland: Fantasy MMORPG, ID 6813125624, bundle `com.hitmakers.mirrorland`, team `H7922DSTW5` | Архив Xcode. Debug/TestFlight используют релизные стенды, магазинная сборка — прод. |

У iOS в `develop` и `master` находится нужный Mirrorland. В `main`
другое приложение (`com.hitmakers.aof`, другая команда). Для сверки статуса
проверь фактическую карточку.

Для отдельного запроса на упаковку получи `store`, `package` и для Play вариант
`staging` или `release`. Недостающие параметры уточни. Упаковка заканчивается
передачей подписанного артефакта. Публикация в магазине, коммит и push требуют
соответствующего запроса. Смена `applicationId` создаёт другой пакет. Для явно запрошенной
другой карточки меняй только `applicationId` и ожидание instrumented test,
сохраняя Java-пакет и namespace. Старые примеры с `com.hitmakers.aof` или
`com.hitmakers.mirrorland` для Play не определяют текущую карточку Mirrorland.
Сверь пакет и версию по checkout и живой карточке. Используй `versionCode`
строго выше всех уже загруженных кодов, включая черновики и другие дорожки.
Для первой загрузки нового пакета допустим текущий свободный код.

## Упаковка и проверка

1. Проверь доступные CI jobs или runner нужной платформы и возвращаемые ими
   артефакты. Shell worker работает на Linux. JDK сам по себе не предоставляет
   Android SDK, build-tools, подпись, macOS Keychain, Xcode или устройства.
   Используй версию SDK из выбранной ветки и Gradle wrapper этого репозитория.
2. Для RuStore на runner с SDK выполни `./gradlew :app:assembleRelease`.
   Проверь `app/build/outputs/apk/release/`, подпись APK (V1/V2) через
   `apksigner verify --print-certs`, пакет и версию через `aapt dump badging`.
   Сверь отпечаток с предыдущим выпуском, URL — с магазинным. При ошибке
   разрешения RuStore BOM проверь Maven-репозиторий RuStore в настройках
   Gradle. Для публикации используй указанную карточку, загрузи APK, заполни
   «Что нового?» и сохрани черновик или отправь на модерацию по запросу.
3. Для Play Internal выполни `./gradlew :app:bundleStaging`, для прода —
   `./gradlew :app:bundleRelease`. Артефакт в `app/build/outputs/bundle/<вариант>/`.
   Проверь итоговый manifest пакета/версии, подпись AAB через
   `jarsigner -verify -certs` и отпечаток upload certificate, а также реальные
   адреса, зашитые в AAB. В debug/staging `USES_DEV_STANDS` сохраняет тестовые
   адреса после routing. У production — собственная сборка с новым кодом.
4. Для iOS используй macOS runner с Xcode, схемой `aof`, Apple Distribution
   identity команды и профилем с Sign in with Apple. Проверь version/build
   в App Store Connect, увеличь build, сверь marketing version и target,
   заархивируй и проверь IPA. Работу по подписи и загрузке исполняет
   настроенный runner. Не запрашивай личный Keychain или закрытый ключ в чат.
5. Для готового артефакта укажи пакет, версию/код, вариант, адреса, результат
   подписи и доступную ссылку. Если для шага нет runner, SDK, signing identity
   или store integration, подготовь изменения и назови конкретную зависимость.
   Вывод Gradle, загрузка файла и доступность тестировщикам — разные события.

## Доступ к магазинам и выпуск

Машинный доступ магазина должен принадлежать доверенной интеграции или CI.
Её credentials остаются в её контексте. Ручные утилиты рабочего компьютера
`play-api.py` и `asc-api.py` не входят в worker.

- Google Play Android Publisher API использует service account, допущенный
  к конкретному пакету. Для проверки создай пустой edit, прочитай tracks и
  удали edit. Для выпуска создай edit, загрузи подписанный AAB, возьми
  `versionCode` из ответа, выставь выпуск на `internal` со статусом
  `completed`, commit edit, затем перечитай дорожку. При обрыве связи сначала
  проверь состояние edit/дорожки. Для production нужно явное поручение и
  новый release AAB. Используй черновик, если не указан охват публикации.
  Поэтапный процент или выпуск всем бери из запроса. После production
  проверь, что у internal staging код выше, чтобы тестировщики получали стенд.
- App Store Connect использует доступ команды к карточке 6813125624. Перед
  загрузкой сверь имя, bundle, последние builds и версии. API key для ASC,
  сертификат для подписи приложения и ключ Sign in with Apple имеют разное
  назначение. После загрузки проверь обработку и доступ именно нужной группе
  TestFlight. Отчёт о загрузке IPA ещё не подтверждает доступ тестировщиков.
- Когда сборка доступна внутренним тестировщикам, по разнице с предыдущей доступной
  сборкой определи вошедшие задачи и переведи их в **RELEASE TESTING**.
  Проверяй состав для каждой платформы, особенно для общей задачи. Состояние
  production и модерация RuStore — отдельные операции.

## Вход и проверка на устройствах

Оболочка открывает веб-клиент в WebView. Для нового игрока проверь выбор мира
по языку до создания персонажа, для существующего — вход в мир его аккаунта.
После входа язык интерфейса меняется с сохранением мира, ID и прогресса.
Проверь регистрацию гостя, занятый ник (409), выбор при уже привязанном
аккаунте (422), отмену, возврат из системного окна и повторный вход после
переустановки. Фиксируй build, источник установки, платформу, язык, домен
и ID тестового персонажа до/после. Для старого сценария выбора мира и оплат
используй [матрицу AOF-2946](aof-2946-qa.md) в контексте его задачи.

У Google на Android сверяй пакет и SHA-1 **установленного APK из Play**
с Android OAuth client. Сертификат для загрузки AAB и сертификат Play App
Signing отличаются. Web client ID того же проекта задаёт audience для сервера.
На Play ожидается Credential Manager, на iOS — системный вход. При сбое
Apple на Android проверь Services ID, точный HTTPS Return URL, домен callback
и `aud`. Для iOS сверь bundle, team, entitlement и provisioning profile.
Проверяй выдачу профиля и ID после системного окна, в обеих локалях. Изменения
логина не должны автоматически объединять прогресс разных персонажей.

Подробные схемы входа и проверки — [Мобильные приложения](https://hitmakers.atlassian.net/wiki/spaces/AOF/pages/923926530).
Для оператора магазина есть [скриншоты консолей](https://hitmakers.atlassian.net/wiki/spaces/AOF/pages/906526721).
