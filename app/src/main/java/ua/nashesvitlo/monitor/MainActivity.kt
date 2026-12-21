package ua.nashesvitlo.monitor

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.ClipData
import android.content.ClipboardManager
import android.content.pm.PackageManager
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.ViewGroup
import android.widget.*
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.style.ForegroundColorSpan

class MainActivity : Activity() {
    companion object {
        @Volatile private var activeInstance: MainActivity? = null

        @JvmStatic
        fun updateMonitorStatus(message: String) {
            if (Looper.myLooper() == Looper.getMainLooper()) {
                activeInstance?.showMonitorStatus(message)
            } else {
                Handler(Looper.getMainLooper()).post {
                    activeInstance?.showMonitorStatus(message)
                }
            }
        }
    }

    @Volatile private var diagnosticRefreshRunning = false
    @Volatile private var diagnosticRefreshPending = false
    @Volatile private var diagnosticPythonTask: java.util.concurrent.FutureTask<String>? = null
    @Volatile private var latestStatusMessage = "Моніторинг не працює"

    private fun colorizedDiagnostics(value: String): SpannableStringBuilder {
        val result = SpannableStringBuilder(value)
        val errorColor = 0xFFD32F2F.toInt()
        val normalColor = 0xFF2196F3.toInt()
        val greenColor = 0xFF00C853.toInt()
        val yellowColor = 0xFFFFC857.toInt()

        val errorTerms = listOf(
            "помилка", "не вдалося", "не виконано", "помилк",
            "error", "exception", "failed", "traceback",
            "connectionerror", "timeout", "socket",
            "connection refused", "connection reset",
            "проблема з'єднання"
        )

        val greenPhrases = listOf(
            "моніторинг працює!",
            "інтернет відновлено.",
            "з'єднання з telegram відновлено"
        )

        val yellowPhrases = listOf(
            "моніторинг не працює!",
            "моніторинг не запущено!",
            "інету ліхтар!",
            "інтернет втрачено.",
            "недоступне",
            "відсутнє"
        )

        val bluePhrases = listOf(
            "monitor_error.log: вміст приховано"
        )

        val bluePatterns = listOf(
            Regex("наступна спроба через [0-9]+ с\\.?", RegexOption.IGNORE_CASE),
            Regex("очікую[^.]*\\.{0,3}", RegexOption.IGNORE_CASE),
            Regex("перепідключення[^.]*\\.{0,3}", RegexOption.IGNORE_CASE),
            Regex("очікування[^.]*\\.{0,3}", RegexOption.IGNORE_CASE)
        )

        val timestampPattern =
            Regex("^\\d{2}\\.\\d{2}\\.\\d{4} \\d{2}:\\d{2}:\\d{2} \\|")

        var start = 0
        while (start < value.length) {
            val end = value.indexOf('\n', start).let {
                if (it < 0) value.length else it
            }
            val line = value.substring(start, end)
            val lower = line.lowercase()
            val trimmed = lower.trim()

            val isBlueDiagnosticLine =
                trimmed == "asyncio.exceptions.cancellederror" ||
                trimmed == "traceback (most recent call last):" ||
                trimmed == "===== monitor_error.log =====" ||
                trimmed.startsWith("файл: monitor_error.log") ||
                bluePhrases.any { lower.contains(it) }

            val isYellowLine = yellowPhrases.any { lower.contains(it) }
            val baseColor = when {
                isBlueDiagnosticLine -> normalColor
                isYellowLine -> yellowColor
                errorTerms.any { lower.contains(it) } -> errorColor
                else -> normalColor
            }

            if (end > start) {
                result.setSpan(
                    ForegroundColorSpan(baseColor),
                    start, end, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                )

                val timestamp = timestampPattern.find(line)
                if (timestamp != null) {
                    result.setSpan(
                        ForegroundColorSpan(normalColor),
                        start + timestamp.range.first,
                        start + timestamp.range.last + 1,
                        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                    )
                }

                fun applyPhrases(phrases: List<String>, color: Int) {
                    for (phrase in phrases) {
                        var index = lower.indexOf(phrase)
                        while (index >= 0) {
                            result.setSpan(
                                ForegroundColorSpan(color),
                                start + index,
                                start + index + phrase.length,
                                Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                            )
                            index = lower.indexOf(phrase, index + phrase.length)
                        }
                    }
                }

                applyPhrases(greenPhrases, greenColor)
                applyPhrases(yellowPhrases, yellowColor)
                applyPhrases(bluePhrases, normalColor)

                // Крапка відповідає фактичному заголовку стану.
                if (line.startsWith("●")) {
                    val dotColor = when {
                        lower.contains("моніторинг працює!") &&
                            !lower.contains("не працює") -> greenColor
                        lower.contains("моніторинг не працює!") ||
                            lower.contains("моніторинг не запущено!") ||
                            lower.contains("інету ліхтар!") -> yellowColor
                        else -> normalColor
                    }
                    result.setSpan(
                        ForegroundColorSpan(dotColor),
                        start, start + 1,
                        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                    )
                }

                // У змішаному повідомленні помилка червона навіть
                // тоді, коли попередня частина рядка жовта.
                val errorLabel = lower.indexOf("помилка:")
                if (errorLabel >= 0) {
                    result.setSpan(
                        ForegroundColorSpan(errorColor),
                        start + errorLabel, end,
                        Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                    )
                }

                // Синій текст повторної спроби має перевагу над червоним
                // фрагментом помилки.
                for (pattern in bluePatterns) {
                    for (match in pattern.findAll(line)) {
                        result.setSpan(
                            ForegroundColorSpan(normalColor),
                            start + match.range.first,
                            start + match.range.last + 1,
                            Spanned.SPAN_EXCLUSIVE_EXCLUSIVE
                        )
                    }
                }
            }

            start = end + 1
        }
        return result
    }

    private fun statusHeadline(message: String): String {
        if (!MonitorService.isRunning()) {
            return "Моніторинг не працює!"
        }

        val lower = message.lowercase()
        return when {
            lower.contains("інету ліхтар") ||
                lower.contains("недоступне") ||
                lower.contains("відсутнє") ||
                lower.contains("проблема з'єднання") ->
                "Інету ліхтар!"
            else -> "Моніторинг працює!"
        }
    }

    private fun showMonitorStatus(message: String) {
        if (!::status.isInitialized) return
        latestStatusMessage = message
        val log = MonitorService.diagnosticLog()
        status.text = colorizedDiagnostics(
            "●  ${statusHeadline(message)}" +
                if (log.isBlank()) "" else "\n\n$log"
        )
        if (::monitorToggle.isInitialized) updateMonitorToggle()
        refreshFullDiagnostics()
    }

    private fun refreshFullDiagnostics() {
        synchronized(this) {
            diagnosticRefreshPending = true
            if (diagnosticRefreshRunning) return
            diagnosticRefreshRunning = true
        }
        Thread {
            try {
                while (true) {
                    val message = synchronized(this) {
                        diagnosticRefreshPending = false
                        latestStatusMessage
                    }
                    val statusLog = MonitorService.diagnosticLog()
                        .ifBlank { MonitorService.currentStatus() }

                    var pythonTask = diagnosticPythonTask
                    if (pythonTask == null) {
                        pythonTask = java.util.concurrent.FutureTask<String> {
                            TelegramRuntime.run {
                                val module = com.chaquo.python.Python.getInstance()
                                    .getModule("telegram_engine")
                                val storageLog = try {
                                    module.callAttr("monitor_storage_diagnostics").toString()
                                } catch (e: Exception) {
                                    "Не вдалося отримати діагностику сховища: ${e.message}"
                                }
                                "===== STORAGE DIAGNOSTICS =====\n$storageLog" +
                                    "\n\nMONITOR_ERROR.LOG: вміст приховано"
                            }
                        }
                        diagnosticPythonTask = pythonTask
                        val taskToRun = pythonTask
                        Thread({ taskToRun.run() }, "diagnostic-python").apply {
                            isDaemon = true
                            start()
                        }
                    }

                    val pythonDiagnostics = try {
                        pythonTask.get(5, java.util.concurrent.TimeUnit.SECONDS).also {
                            if (diagnosticPythonTask === pythonTask) {
                                diagnosticPythonTask = null
                            }
                        }
                    } catch (_: java.util.concurrent.TimeoutException) {
                        "Діагностика Python затримується понад 5 с. Моніторинг не переривався."
                    } catch (e: Exception) {
                        if (diagnosticPythonTask === pythonTask) {
                            diagnosticPythonTask = null
                        }
                        "Не вдалося отримати діагностику Python: ${e.message}"
                    }

                    runOnUiThread {
                        if (activeInstance === this@MainActivity && ::status.isInitialized) {
                            status.text = colorizedDiagnostics(
                                "●  ${statusHeadline(message)}\n\n$statusLog\n\n$pythonDiagnostics"
                            )
                        }
                    }
                    val repeat = synchronized(this) {
                        if (diagnosticRefreshPending) true else {
                            diagnosticRefreshRunning = false
                            false
                        }
                    }
                    if (!repeat) break
                }
            } catch (e: Exception) {
                synchronized(this) {
                    diagnosticRefreshRunning = false
                }
                MonitorService.logDiagnostic(
                    "DIAGNOSTICS REFRESH ERROR: ${e.javaClass.simpleName}: ${e.message}"
                )
            }
        }.start()
    }

    override fun onResume() {
        super.onResume()
        activeInstance = this
        if (::status.isInitialized) {
            showMonitorStatus(MonitorService.currentStatus())
        }
    }

    override fun onDestroy() {
        if (activeInstance === this) activeInstance = null
        super.onDestroy()
    }

    private val bg = 0xFF101512.toInt()
    private val panel = 0xFF1B241E.toInt()
    private val green = 0xFF28C76F.toInt()
    private val muted = 0xFF00C853.toInt()
    private val disabledText = 0xFF9E9E9E.toInt()
    private lateinit var role: Spinner
    private lateinit var delay: EditText
    private lateinit var sources: EditText
    private lateinit var target: EditText
    private lateinit var groups: EditText
    private lateinit var status: TextView
    private lateinit var apiId: EditText
    private lateinit var apiHash: EditText
    private lateinit var phone: EditText
    private lateinit var botToken: EditText
    private lateinit var loginCode: EditText
    private lateinit var twoFaPassword: EditText
    private lateinit var authStatus: TextView
    private lateinit var monitorToggle: Button

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 10)
        }
        render()
    }

    private fun render() {
        val saved = SettingsStore.load(this)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(8), dp(12), dp(8))
            setBackgroundColor(bg)
        }
        val mainScreen = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
        }

        val openSection: (String, LinearLayout) -> Unit = { title, panel ->
            root.removeAllViews()
            val page = LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setBackgroundColor(bg)
            }
            val heading = section("▼  $title").apply {
                setTextColor(0xFF8674D8.toInt())
                textSize = 15f
                setPadding(dp(12), dp(14), dp(12), dp(14))
                setBackgroundColor(panelColor())
                setOnClickListener {
                    root.removeAllViews()
                    root.addView(mainScreen, LinearLayout.LayoutParams(
                        ViewGroup.LayoutParams.MATCH_PARENT,
                        ViewGroup.LayoutParams.MATCH_PARENT
                    ))
                }
            }
            page.addView(card(heading))
            (panel.parent as? ViewGroup)?.removeView(panel)
            val scroll = ScrollView(this).apply {
                isFillViewport = true
                addView(panel)
            }
            page.addView(scroll, LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f
            ))
            root.addView(page, LinearLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.MATCH_PARENT
            ))
        }

        mainScreen.addView(text("⚡  Nashe Svitlo Monitor", 25, 0xFF9C27B0.toInt(), true))
        mainScreen.addView(text("Моніторинг електроенергії!", 13, muted, false).apply {
            setPadding(0, dp(5), 0, dp(22))
        })
        mainScreen.addView(section("РОЛЬ ПРИСТРОЮ"))
        role = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Основний — публікує без затримки", "Резервний — перевіряє публікацію"))
            setSelection(saved.role.coerceIn(0, 1))
        }
        mainScreen.addView(card(role))
        mainScreen.addView(text(
            "Кожен пристрій моніторитиме всі джерела. Резервний пристрій чекатиме заданий час і перевірятиме історію каналу призначення перед публікацією.",
            13, muted, false
        ).apply { setPadding(dp(2), dp(6), dp(2), dp(12)) })

        val delayContainer = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        delayContainer.addView(section("ЗАТРИМКА РЕЗЕРВУВАННЯ, СЕКУНДИ"))
        delay = edit(
            if (saved.role == MonitorSettings.ROLE_BACKUP) saved.backupDelaySeconds.toString() else "0",
            "Наприклад, 10", android.text.InputType.TYPE_CLASS_NUMBER
        )
        delay.isEnabled = role.selectedItemPosition == MonitorSettings.ROLE_BACKUP
        delay.setTextColor(if (delay.isEnabled) 0xFFFFFFFF.toInt() else disabledText)
        delayContainer.addView(card(delay))
        delayContainer.visibility = if (role.selectedItemPosition == MonitorSettings.ROLE_BACKUP) android.view.View.VISIBLE else android.view.View.GONE
        mainScreen.addView(delayContainer)

        role.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: android.view.View?, position: Int, id: Long) {
                val backup = position == MonitorSettings.ROLE_BACKUP
                delay.isEnabled = backup
                delay.setTextColor(if (backup) 0xFFFFFFFF.toInt() else disabledText)
                delayContainer.visibility = if (backup) android.view.View.VISIBLE else android.view.View.GONE
                if (!backup) delay.setText("0")
                else if (delay.text.isNullOrBlank() || delay.text.toString() == "0") delay.setText("10")
            }
            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }

        val channelsContent = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, dp(4), 0, dp(12))
        }
        sources = edit(saved.sourceChannels, "@channel",
            android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE).apply {
            minLines = 2
            gravity = Gravity.TOP
        }
        channelsContent.addView(section("КАНАЛИ-ДЖЕРЕЛА (ПО ОДНОМУ НА РЯДОК)"))
        channelsContent.addView(card(sources))
        target = edit(saved.targetChannel, "https://t.me/channel", android.text.InputType.TYPE_CLASS_TEXT)
        channelsContent.addView(section("КАНАЛ ПРИЗНАЧЕННЯ"))
        channelsContent.addView(card(target))
        channelsContent.addView(section("ГРУПИ ДЛЯ МОНІТОРИНГУ"))
        groups = edit(saved.groups, "Наприклад: 51 або 51, 51.1, 39",
            android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE).apply {
            minLines = 1
            gravity = Gravity.TOP
        }
        channelsContent.addView(card(groups))
        channelsContent.addView(text(
            "Вкажи номери груп через кому або з нового рядка. Можна залишити одну групу або додати декілька.",
            12, muted, false
        ).apply { setPadding(dp(2), dp(4), dp(2), dp(12)) })

        val channelsToggle = section("▶  КАНАЛИ І ГРУПИ").apply {
            setTextColor(0xFF8674D8.toInt())
            textSize = 15f
            setPadding(dp(12), dp(14), dp(12), dp(14))
            setBackgroundColor(panel)
            setOnClickListener { openSection("КАНАЛИ І ГРУПИ", channelsContent) }
        }
        mainScreen.addView(card(channelsToggle))

        val authContent = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(0, dp(4), 0, dp(12))
        }
        val credentials = CredentialsStore.load(this)
        apiId = edit(credentials?.apiId ?: "", "API ID", android.text.InputType.TYPE_CLASS_NUMBER)
        apiHash = edit(credentials?.apiHash ?: "", "API Hash", android.text.InputType.TYPE_CLASS_TEXT)
        phone = edit(credentials?.phone ?: "", "+380...", android.text.InputType.TYPE_CLASS_PHONE)
        botToken = edit(credentials?.botToken ?: "", "Токен бота", android.text.InputType.TYPE_CLASS_TEXT)
        authContent.addView(card(apiId))
        authContent.addView(card(apiHash))
        authContent.addView(card(phone))
        authContent.addView(card(botToken))

        val saveCredentials = Button(this).apply {
            text = "ЗБЕРЕГТИ TELEGRAM-ДАНІ"
            setOnClickListener { saveTelegramCredentials() }
        }
        authContent.addView(saveCredentials, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ))

        val requestCode = Button(this).apply {
            text = "ОТРИМАТИ КОД ВХОДУ"
            setOnClickListener { requestTelegramCode() }
        }
        authContent.addView(requestCode, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ))

        loginCode = edit("", "Код із Telegram", android.text.InputType.TYPE_CLASS_NUMBER)
        twoFaPassword = edit("", "Пароль 2FA (якщо Telegram попросить)",
            android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD)
        authContent.addView(card(loginCode))
        authContent.addView(card(twoFaPassword))

        val finishLogin = Button(this).apply {
            text = "ПІДТВЕРДИТИ ВХІД"
            setOnClickListener { completeTelegramLogin() }
        }
        authContent.addView(finishLogin, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ))

        authStatus = text("Стан авторизації: не перевірено", 13, muted, false)
        authContent.addView(authStatus.apply {
            setPadding(dp(2), dp(8), 0, dp(12))
        })

        val save = Button(this).apply {
            text = "ЗБЕРЕГТИ НАЛАШТУВАННЯ"
            setTextColor(0xFFFFFFFF.toInt())
            setBackgroundColor(0xFF2196F3.toInt())
            setOnClickListener { saveSettings(saved.deviceId) }
        }
        authContent.addView(save, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(52)
        ))

        authContent.addView(section("ВАЖЛИВО"))
        authContent.addView(text(
            "Telegram-дані зберігаються зашифрованими ключем Android Keystore. Код входу та пароль 2FA використовуються лише для авторизації й не зберігаються в налаштуваннях.",
            13, muted, false
        ))

        val authToggle = section("▶  АВТОРИЗАЦІЯ ТГ").apply {
            setTextColor(0xFF8674D8.toInt())
            textSize = 15f
            setPadding(dp(12), dp(14), dp(12), dp(14))
            setBackgroundColor(panel)
            setOnClickListener { openSection("АВТОРИЗАЦІЯ ТГ", authContent) }
        }
        mainScreen.addView(card(authToggle))

        val copyDiagnostics = Button(this).apply {
            text = "СКОПІЮВАТИ ДІАГНОСТИКУ"
            setOnClickListener {
                isEnabled = false
                Thread {
                    val androidPersistentLog =
                        MonitorService.persistentDiagnosticLog(this@MainActivity)
                    val statusLog = MonitorService.diagnosticLog()
                        .ifBlank { MonitorService.currentStatus() }
                    val errorLog = try {
                        TelegramRuntime.run {
                            com.chaquo.python.Python.getInstance()
                                .getModule("telegram_engine")
                                .callAttr("monitor_error_log")
                                .toString()
                        }
                    } catch (e: Exception) {
                        "Не вдалося отримати monitor_error.log: ${e.message}"
                    }
                    val storageLog = try {
                        TelegramRuntime.run {
                            com.chaquo.python.Python.getInstance()
                                .getModule("telegram_engine")
                                .callAttr("monitor_storage_diagnostics")
                                .toString()
                        }
                    } catch (e: Exception) {
                        "Не вдалося отримати діагностику сховища: ${e.message}"
                    }
                    val diagnostic =
                        "===== ANDROID PERSISTENT DIAGNOSTICS =====\n$androidPersistentLog" +
                        "\n\n===== CURRENT ANDROID STATUS =====\n$statusLog" +
                        "\n\n===== STORAGE DIAGNOSTICS =====\n$storageLog" +
                        if (errorLog.isNotBlank()) {
                            "\n\n===== MONITOR_ERROR.LOG =====\n$errorLog"
                        } else {
                            "\n\nMONITOR_ERROR.LOG: файл відсутній або порожній"
                        }
                    runOnUiThread {
                        val clipboard = getSystemService(CLIPBOARD_SERVICE) as ClipboardManager
                        clipboard.setPrimaryClip(
                            ClipData.newPlainText("Діагностика", diagnostic)
                        )
                        isEnabled = true
                        Toast.makeText(
                            this@MainActivity,
                            "Діагностику скопійовано",
                            Toast.LENGTH_SHORT
                        ).show()
                    }
                }.start()
            }
        }
        outlineButton(saveCredentials)
        outlineButton(requestCode)
        outlineButton(finishLogin)
        outlineButton(copyDiagnostics)
        mainScreen.addView(copyDiagnostics, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ))

        monitorToggle = Button(this).apply {
            setOnClickListener {
                if (MonitorService.isRunning()) {
                    SettingsStore.setMonitoringEnabled(this@MainActivity, false)
                    val intent = Intent(this@MainActivity, MonitorService::class.java).apply {
                        action = MonitorService.ACTION_STOP
                    }
                    startService(intent)
                } else {
                    val config = saveSettings(saved.deviceId) ?: return@setOnClickListener
                    saveTelegramCredentials() ?: return@setOnClickListener
                    SettingsStore.setMonitoringEnabled(this@MainActivity, true)
                    val intent = Intent(this@MainActivity, MonitorService::class.java).apply {
                        action = MonitorService.ACTION_START
                        putExtra(MonitorService.EXTRA_ROLE, config.role)
                        putExtra(MonitorService.EXTRA_DELAY, config.backupDelaySeconds)
                        putExtra(MonitorService.EXTRA_GROUPS, config.groups)
                    }
                    if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
                    MonitorService.updateStatus("Запускається моніторинг Telegram")
                }
                updateMonitorToggle()
            }
        }
        mainScreen.addView(monitorToggle, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(52)
        ))
        updateMonitorToggle()

        val batteryExemptionButton = Button(this).apply {
            text = "ДОЗВОЛИТИ РОБОТУ У ФОНОВОМУ РЕЖИМІ"
            setOnClickListener {
                if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
                    Toast.makeText(
                        this@MainActivity,
                        "Для цієї версії Android дозвіл не потрібен",
                        Toast.LENGTH_LONG
                    ).show()
                } else {
                    val powerManager = getSystemService(POWER_SERVICE) as PowerManager
                    if (powerManager.isIgnoringBatteryOptimizations(packageName)) {
                        Toast.makeText(
                            this@MainActivity,
                            "Застосунок уже виключено з оптимізації батареї",
                            Toast.LENGTH_LONG
                        ).show()
                    } else {
                        android.app.AlertDialog.Builder(this@MainActivity)
                            .setTitle("Робота у фоновому режимі")
                            .setMessage(
                                "Дозвіл зменшує ризик зупинки моніторингу системою для економії батареї. " +
                                "Він не вимикає всі обмеження MIUI та не гарантує безперервну роботу."
                            )
                            .setNegativeButton("Скасувати", null)
                            .setPositiveButton("Продовжити") { _, _ ->
                                try {
                                    startActivity(
                                        Intent(
                                            Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                                            Uri.parse("package:$packageName")
                                        )
                                    )
                                } catch (e: Exception) {
                                    Toast.makeText(
                                        this@MainActivity,
                                        "Не вдалося відкрити запит дозволу: ${e.message}",
                                        Toast.LENGTH_LONG
                                    ).show()
                                }
                            }
                            .show()
                    }
                }
            }
        }
        outlineButton(batteryExemptionButton)
        batteryExemptionButton.setBackgroundColor(0xFF7B1FA2.toInt())
        mainScreen.addView(batteryExemptionButton, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, dp(48)
        ))

        mainScreen.addView(section("СТАН ПРИСТРОЮ"))
        val statusScroll = ScrollView(this).apply {
            isFillViewport = true
            isVerticalScrollBarEnabled = true
            setBackgroundColor(panel)
        }
        status = text("●  Моніторинг не запущено!", 13, 0xFFFFC857.toInt(), false).apply {
            setPadding(dp(12), dp(10), dp(12), dp(10))
            gravity = Gravity.TOP or Gravity.START
            setTextIsSelectable(true)
        }
        statusScroll.addView(status, FrameLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.WRAP_CONTENT
        ))
        mainScreen.addView(statusScroll, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f
        ).apply {
            topMargin = dp(4)
        })
        showMonitorStatus(MonitorService.currentStatus())

        root.addView(mainScreen, LinearLayout.LayoutParams(
            ViewGroup.LayoutParams.MATCH_PARENT,
            ViewGroup.LayoutParams.MATCH_PARENT
        ))
        setContentView(root)
    }

    private fun panelColor() = panel

    private fun updateMonitorToggle() {
        val running = MonitorService.isRunning()
        monitorToggle.text = if (running) "ЗУПИНИТИ" else "ЗАПУСТИТИ МОНІТОРИНГ"
        monitorToggle.setTextColor(0xFFFFFFFF.toInt())
        monitorToggle.setBackgroundColor(if (running) 0xFFD32F2F.toInt() else green)
    }

    private fun currentCredentials(): CredentialsStore.Credentials? {
        val id = apiId.text.toString().trim()
        val hash = apiHash.text.toString().trim()
        val phoneValue = phone.text.toString().trim()
        val token = botToken.text.toString().trim()
        if (id.toLongOrNull() == null || hash.isBlank() || phoneValue.isBlank() || token.isBlank()) {
            Toast.makeText(this, "Заповни API ID, API Hash, номер телефону та токен бота", Toast.LENGTH_LONG).show()
            return null
        }
        return CredentialsStore.Credentials(id, hash, phoneValue, token)
    }

    private fun saveTelegramCredentials(): CredentialsStore.Credentials? {
        val value = currentCredentials() ?: return null
        CredentialsStore.save(this, value)
        Toast.makeText(this, "Telegram-дані збережено в зашифрованому вигляді", Toast.LENGTH_LONG).show()
        return value
    }

    private fun requestTelegramCode() {
        val value = saveTelegramCredentials() ?: return
        authStatus.text = "Надсилаємо запит коду..."
        Thread {
            try {
                val result = TelegramRuntime.requestLoginCode(value.apiId.toLong(), value.apiHash, value.phone).toString()
                runOnUiThread {
                    authStatus.text = if (result.contains("CODE_SENT")) "Код запитано. Перевір Telegram або SMS і введи його нижче." else "Відповідь Telegram: $result"
                }
            } catch (e: Exception) { runOnUiThread { authStatus.text = "Помилка: ${e.message}" } }
        }.start()
    }

    private fun completeTelegramLogin() {
        val value = saveTelegramCredentials() ?: return
        val code = loginCode.text.toString().trim()
        val password = twoFaPassword.text.toString()
        if (code.isBlank() && password.isBlank()) {
            Toast.makeText(this, "Введи код входу", Toast.LENGTH_LONG).show(); return
        }
        authStatus.text = "Перевіряємо авторизацію..."
        Thread {
            try {
                val result = TelegramRuntime.finishLogin(value.apiId.toLong(), value.apiHash, value.phone, code, password).toString()
                runOnUiThread {
                    authStatus.text = when {
                        result.contains("PASSWORD_REQUIRED") -> "Telegram просить пароль 2FA. Введи його та натисни підтвердження ще раз."
                        result.contains("AUTHORIZED") -> { loginCode.setText(""); twoFaPassword.setText(""); "Авторизацію Telegram успішно завершено." }
                        else -> "Відповідь Telegram: $result"
                    }
                }
            } catch (e: Exception) { runOnUiThread { authStatus.text = "Помилка: ${e.message}" } }
        }.start()
    }

    private fun saveSettings(id: String): MonitorSettings? {
        val isBackup = role.selectedItemPosition == MonitorSettings.ROLE_BACKUP
        val seconds = if (isBackup) delay.text.toString().toLongOrNull() ?: 10L else 0L
        if (isBackup && seconds !in 1L..3600L) {
            Toast.makeText(this, "Затримка має бути від 1 до 3600 секунд", Toast.LENGTH_LONG).show()
            return null
        }
        val sourceText = sources.text.toString().trim()
        val targetText = target.text.toString().trim()
        val groupText = groups.text.toString().trim()
        val parsedGroups = groupText.split(Regex("[,;\\s]+" )).filter { it.isNotBlank() }
        if (parsedGroups.isEmpty() || parsedGroups.any { !it.matches(Regex("\\d+(?:\\.\\d+)?")) }) {
            Toast.makeText(this, "Вкажи коректні номери груп, наприклад 51 або 51, 51.1", Toast.LENGTH_LONG).show()
            return null
        }
        if (sourceText.isBlank() || targetText.isBlank()) {
            Toast.makeText(this, "Заповни канали-джерела та канал призначення", Toast.LENGTH_LONG).show()
            return null
        }
        val config = MonitorSettings(role = role.selectedItemPosition, backupDelaySeconds = seconds, sourceChannels = sourceText, targetChannel = targetText, groups = parsedGroups.distinct().joinToString(", "), deviceId = id)
        SettingsStore.save(this, config)
        Toast.makeText(this, "Налаштування збережено", Toast.LENGTH_SHORT).show()
        return config
    }

    private fun edit(value: String, hintText: String, type: Int) = EditText(this).apply {
        setText(value); hint = hintText; setTextColor(0xFFFFFFFF.toInt()); textSize = 15f
        setHintTextColor(disabledText); inputType = type
    }
    private fun section(value: String) = text(value, 11, 0xFFBA55D3.toInt(), true).apply { setPadding(dp(2), dp(7), 0, dp(3)) }
    private fun text(value: String, size: Int, color: Int, bold: Boolean) = TextView(this).apply {
        text = value; textSize = size.toFloat(); setTextColor(color)
        if (bold) setTypeface(typeface, android.graphics.Typeface.BOLD)
    }
    private fun outlineButton(button: Button) {
        button.setBackgroundColor(0xFF2196F3.toInt())
        button.setTextColor(0xFFFFFFFF.toInt())
        button.foreground = android.graphics.drawable.GradientDrawable().apply {
            setColor(android.graphics.Color.TRANSPARENT)
            setStroke(dp(1), android.graphics.Color.BLACK)
            cornerRadius = dp(4).toFloat()
        }
    }

    private fun card(view: android.view.View): LinearLayout = LinearLayout(this).apply {
        setPadding(dp(14), dp(10), dp(14), dp(10)); setBackgroundColor(panel); gravity = Gravity.CENTER_VERTICAL
        addView(view, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { bottomMargin = dp(4) }
    }
    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()
}
