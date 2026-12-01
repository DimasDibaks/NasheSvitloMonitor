# Nashe Svitlo Monitor — Android project

Android app source for a decentralized primary/backup Telegram outage-monitoring setup.

## Implemented in source
- Dark Ukrainian Android settings screen.
- Primary / backup device role and configurable backup delay.
- Default sources `@esvitlo_kyiv_ua` and `https://t.me/my_test_1234567890`.
- Default destination `https://t.me/nashe_svitlo`.
- Chaquopy 17.2.0 embeds Python 3.13; Telethon 1.45.0 is declared as a Python dependency.
- Telethon user-session login-code and 2FA helper functions.
- `monitor_core.py` contains the Android-side monitor pipeline: source event handlers, 30-second polling, group 51/date filtering, exclusions, emergency bypass, Ukrainian short-message formatting, local JSON state, backup delay and destination-history checks, and daily pin/unpin handling.
- Each installation stores its user and bot sessions in its own private app directory.

## Integration status — version 0.6.0
- Telegram login screen is wired to Telethon: request code, enter code, and enter the 2FA password only if Telegram requests it.
- Credentials are encrypted with AES-GCM using an Android Keystore key.
- The foreground service loads the encrypted credentials, verifies that the user session is authorized, and starts the embedded Python monitor on a dedicated thread.
- The service passes the configured source channels, destination, device role, backup delay, and user-selected groups into the Python monitor.
- Stopping the Android service requests a clean shutdown of the Python monitor.
- The Python bridge now forwards the selected groups and exposes a cross-thread stop function.

This remains an unbuilt/unverified source milestone: no Android SDK/Gradle build or live Telegram test has been performed in this environment. Service behavior, Android background restrictions, notification permission, login flow, and live message delivery must be tested on a device before relying on it.

The source port uses the behavior and configuration recovered from the recent working-monitor discussion. Before replacing the working Termux script, compare edge cases against the exact current `monitor.py` on-device; keep Termux running until the APK passes live tests.

## Build requirements
- Android Studio / Gradle.
- JDK 17 or newer.
- Android SDK 35.
- Chaquopy 17.2.0, Android Gradle Plugin 8.7.3.
- ABI filters: `arm64-v8a` and `x86_64`.

## Security
Do not put API hash, bot token, login code, 2FA password, or Telegram session files into source code or a shared ZIP. Each phone must authorize its own Telegram user session. Sharing the bot token between phones allows each holder to publish as that bot; protect it and rotate it if exposed.

## Decentralized failover limitation
A backup waits, then checks the destination history immediately before sending. This reduces duplicates without a central server, but cannot mathematically eliminate a race if the primary's publication is delayed longer than the backup delay.


## Налаштування груп (версія 0.3.0)

У головному екрані є поле «Групи для моніторингу». Можна ввести одну або декілька груп, розділяючи комами, крапкою з комою або пробілами/новими рядками (наприклад `51` або `51, 51.1, 39`). Значення зберігається в налаштуваннях. Фільтр повідомлень і побудова короткого повідомлення використовують список груп, переданий у Python-модуль.

## Авторизація Telegram (версія 0.4.0)

- Додані поля API ID, API Hash, номера телефону та bot token.
- Додані кнопки запиту коду та завершення авторизації з кодом і, за потреби, паролем 2FA.
- Telegram-дані шифруються AES-GCM ключем Android Keystore; сам ключ не зберігається у SharedPreferences.
- Код входу та пароль 2FA не записуються у сховище налаштувань. Тимчасовий `phone_code_hash` зберігається у приватному каталозі застосунку, щоб пережити перезапуск процесу між запитом коду та введенням коду.

Це ще не повна інтеграція запуску моніторингу: фоновій службі потрібно передати розшифровані облікові дані та запустити Python-монітор у власному потоці. APK не зібраний і авторизація не перевірена на реальному Android-пристрої.


## Запуск фонового моніторингу (версія 0.6.0)

Після завершення авторизації кнопка запуску перевіряє збережені облікові дані та стан користувацької Telegram-сесії. Далі Android foreground service запускає Python/Telethon у виділеному потоці. Кнопка зупинки завершує службу та надсилає Python-монітору запит на відключення. Стан роботи наразі відображається у постійному сповіщенні Android; екранний статус не оновлюється в реальному часі.


## Надійність обробки повідомлень (версія 0.6.0)
- Якщо відправлення в Telegram завершується помилкою, повідомлення більше не позначається обробленим завчасно; цикл опитування може повторити спробу.
- Сигнатура останнього розкладу записується після успішного завершення логіки публікації, щоб невдала відправка не блокувала повтор.
- Повідомлення стану про повтор розкладу використовує фактично налаштовані групи, а не фіксовану групу 51.

### Перевірки версії 0.6.0
- Python-модулі перевірені через `py_compile`.
- Android XML-файли перевірені парсером XML.
- ZIP перевіряється командою `unzip -t`.
- Android APK не зібраний: у середовищі немає Gradle та Android SDK. Потрібна збірка в Android Studio і перевірка на телефоні.


## Версія 0.7.0 — додаткові виправлення перед APK-тестом

- Повідомлення, фактично відправлені цим пристроєм, тепер повертають їхні Telegram ID; коротке повідомлення закріплюється за точним ID, без пошуку старого повідомлення з таким самим текстом.
- Пристрій, який лише виявив уже опублікований текст, не намагається закріплювати його. Це зменшує конфлікти між основним і резервними телефонами.
- Додано блокування одночасної обробки одного й того самого повідомлення, яке може прийти і через live-handler, і через опитування.
- Перевірено синтаксис обох Python-модулів.

### Обмеження перевірки

APK у цьому середовищі не збирався: тут немає Gradle, Gradle Wrapper JAR та Android SDK. Потрібна збірка в Android Studio або середовищі з Android SDK. Децентралізована схема резервування також не може математично виключити дубль, якщо основний телефон зависне під час відправлення довше за затримку резервного.


## Версія 0.8.0 — завершення зупинки монітора

- Запит зупинки з Android-потоку тепер передається в asyncio event loop через `call_soon_threadsafe`.
- Зупинка сигналізує фоновим циклам і відключає користувацький клієнт, щоб завершити `run_until_disconnected`.
- Закриття обох Telegram-клієнтів залишається в одному місці — у `finally` основного циклу монітора. Це уникає конкурентного подвійного disconnect.
- Номер версії застосунку та підпис у головному екрані оновлено до 0.8.0.

### Перевірки версії 0.8.0
- Python-модулі перевірені `py_compile`.
- XML маніфесту перевірено парсером.
- ZIP перевірено `unzip -t`.
- Kotlin/Gradle збірка та встановлення на телефон не виконані: середовище не містить Android SDK, Gradle чи Gradle Wrapper JAR.

- Додано точні межі номера групи під час витягування розкладу: вибір `51` більше не захоплює `51.1`.


## Версія 0.9.0 — надійне завершення підключення

- Перероблено `Monitor.run()`: тепер обидва Telegram-клієнти відключаються і глобальний стан очищується навіть тоді, коли помилка виникає під час початкового підключення, авторизації бота або пошуку каналів.
- Фонові задачі опитування та закріплення скасовуються в одному `finally`-блоці.
- Оновлено номер версії до 0.9.0.

### Перевірки версії 0.9.0
- `monitor_core.py` та `telegram_engine.py` проходять `py_compile`.
- ZIP проходить `unzip -t`.
- Повна Android-збірка не виконана: у цьому середовищі відсутні Android SDK, Gradle і Gradle Wrapper JAR; мережеве завантаження Gradle недоступне.
- Для першої реальної перевірки потрібні Android Studio з Android SDK 35 та тестовий телефон. До успішного тесту не вимикай Termux-монітор.

## Автоматична збірка APK через GitHub Actions (версія 1.0.0)

У проєкт додано `.github/workflows/build-apk.yml`. GitHub Actions встановлює JDK 17, Android SDK 35 і Gradle 8.9, після чого виконує `assembleDebug` та публікує APK як артефакт.

### Як отримати APK
1. Створи порожній репозиторій на GitHub (без README, license та .gitignore).
2. Розпакуй цей ZIP і завантаж **вміст** папки проєкту в корінь репозиторію. Папка `.github` має бути завантажена також.
3. Відкрий вкладку **Actions** у репозиторії. Дозволь запуск workflows, якщо GitHub попросить.
4. Вибери **Build Nashe Svitlo Monitor APK** → **Run workflow**.
5. Дочекайся зеленого статусу завершення. Відкрий запуск workflow і внизу завантаж артефакт **NasheSvitloMonitor-debug-apk**.
6. Розпакуй артефакт — усередині буде `app-debug.apk`. Перенеси його на Android і встанови.

Для цього workflow не потрібні API ID, API Hash, номер телефону, код Telegram, пароль 2FA чи токен бота. Їх вводять лише локально в застосунку після встановлення. Не додавай ці секрети в GitHub.

### Важливе обмеження
Цей ZIP містить налаштований автоматичний процес збірки, але **APK ще не створений і не протестований**. Збірка виконається на серверах GitHub після завантаження проєкту в твій репозиторій. Якщо компіляція завершиться помилкою, у вкладці Actions буде журнал, за яким можна виправити конкретну помилку. Навіть успішна компіляція не замінює тест авторизації та реальної публікації в Telegram на телефоні.
