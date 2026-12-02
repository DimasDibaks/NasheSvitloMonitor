package ua.nashesvitlo.monitor

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.ClipData
import android.content.ClipboardManager
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.view.Gravity
import android.view.ViewGroup
import android.widget.*

class MainActivity : Activity() {
    companion object {
        @Volatile private var activeInstance: MainActivity? = null

        @JvmStatic
        fun updateMonitorStatus(message: String) {
            Handler(Looper.getMainLooper()).post {
                activeInstance?.showMonitorStatus(message)
            }
        }
    }

    private fun showMonitorStatus(message: String) {
        if (!::status.isInitialized) return
        status.text = "●  $message"
        status.setTextColor(
            if (message.contains("помил", true)) 0xFFFF5555.toInt()
            else green
        )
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
    private val muted = 0xFF9BA89F.toInt()
    private lateinit var role: Spinner
    private lateinit var delay: EditText
    private lateinit var sources: EditText
    private lateinit var target: EditText
    private lateinit var groups: EditText
    private lateinit var status: TextView
    private lateinit var deviceId: TextView
    private lateinit var apiId: EditText
    private lateinit var apiHash: EditText
    private lateinit var phone: EditText
    private lateinit var botToken: EditText
    private lateinit var loginCode: EditText
    private lateinit var twoFaPassword: EditText
    private lateinit var authStatus: TextView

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
            setPadding(dp(20), dp(24), dp(20), dp(20))
            setBackgroundColor(bg)
        }
        val scroll = ScrollView(this)
        val content = LinearLayout(this).apply { orientation = LinearLayout.VERTICAL }
        scroll.addView(content)

        content.addView(text("⚡  Nashe Svitlo Monitor", 25, 0xFFFFFFFF.toInt(), true))
        content.addView(text("Система резервного моніторингу · версія 1.0.0", 13, muted, false).apply { setPadding(0, dp(5), 0, dp(22)) })
        content.addView(section("СТАН ПРИСТРОЮ"))
        status = text("●  Моніторинг не запущено", 16, 0xFFFFC857.toInt(), true)
        content.addView(card(status))
        deviceId = text("ID пристрою: ${saved.deviceId.take(8)}", 12, muted, false)
        content.addView(deviceId.apply { setPadding(dp(3), dp(8), 0, 0) })

        content.addView(section("РОЛЬ ПРИСТРОЮ"))
        role = Spinner(this).apply {
            adapter = ArrayAdapter(this@MainActivity, android.R.layout.simple_spinner_dropdown_item,
                listOf("Основний — публікує без затримки", "Резервний — перевіряє публікацію"))
            setSelection(saved.role.coerceIn(0, 1))
        }
        content.addView(card(role))

        content.addView(section("ЗАТРИМКА РЕЗЕРВУВАННЯ, СЕКУНДИ"))
        delay = edit(if (saved.role == MonitorSettings.ROLE_BACKUP) saved.backupDelaySeconds.toString() else "0", "Наприклад, 10", android.text.InputType.TYPE_CLASS_NUMBER)
        delay.isEnabled = role.selectedItemPosition == MonitorSettings.ROLE_BACKUP
        role.onItemSelectedListener = object : AdapterView.OnItemSelectedListener {
            override fun onItemSelected(parent: AdapterView<*>?, view: android.view.View?, position: Int, id: Long) {
                delay.isEnabled = position == MonitorSettings.ROLE_BACKUP
                if (position == MonitorSettings.ROLE_PRIMARY) delay.setText("0")
                else if (delay.text.isNullOrBlank() || delay.text.toString() == "0") delay.setText("10")
            }
            override fun onNothingSelected(parent: AdapterView<*>?) {}
        }
        content.addView(card(delay))

        content.addView(section("КАНАЛИ-ДЖЕРЕЛА (ПО ОДНОМУ НА РЯДОК)"))
        sources = edit(saved.sourceChannels, "@channel", android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE).apply {
            minLines = 2; gravity = Gravity.TOP
        }
        content.addView(card(sources))

        content.addView(section("КАНАЛ ПРИЗНАЧЕННЯ"))
        target = edit(saved.targetChannel, "https://t.me/channel", android.text.InputType.TYPE_CLASS_TEXT)
        content.addView(card(target))

        content.addView(section("ГРУПИ ДЛЯ МОНІТОРИНГУ"))
        groups = edit(saved.groups, "Наприклад: 51 або 51, 51.1, 39", android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_FLAG_MULTI_LINE).apply {
            minLines = 1; gravity = Gravity.TOP
        }
        content.addView(card(groups))
        content.addView(text("Вкажи номери груп через кому або з нового рядка. Можна залишити одну групу або додати декілька.", 12, muted, false).apply { setPadding(dp(2), dp(4), dp(2), dp(12)) })

        content.addView(section("АВТОРИЗАЦІЯ TELEGRAM"))
        val credentials = CredentialsStore.load(this)
        apiId = edit(credentials?.apiId ?: "", "API ID", android.text.InputType.TYPE_CLASS_NUMBER)
        apiHash = edit(credentials?.apiHash ?: "", "API Hash", android.text.InputType.TYPE_CLASS_TEXT)
        phone = edit(credentials?.phone ?: "", "+380...", android.text.InputType.TYPE_CLASS_PHONE)
        botToken = edit(credentials?.botToken ?: "", "Токен бота", android.text.InputType.TYPE_CLASS_TEXT)
        content.addView(card(apiId)); content.addView(card(apiHash)); content.addView(card(phone)); content.addView(card(botToken))
        val saveCredentials = Button(this).apply {
            text = "ЗБЕРЕГТИ TELEGRAM-ДАНІ"
            setOnClickListener { saveTelegramCredentials() }
        }
        content.addView(saveCredentials, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)))
        val requestCode = Button(this).apply {
            text = "ОТРИМАТИ КОД ВХОДУ"
            setOnClickListener { requestTelegramCode() }
        }
        content.addView(requestCode, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)))
        loginCode = edit("", "Код із Telegram", android.text.InputType.TYPE_CLASS_NUMBER)
        twoFaPassword = edit("", "Пароль 2FA (якщо Telegram попросить)", android.text.InputType.TYPE_CLASS_TEXT or android.text.InputType.TYPE_TEXT_VARIATION_PASSWORD)
        content.addView(card(loginCode)); content.addView(card(twoFaPassword))
        val finishLogin = Button(this).apply {
            text = "ПІДТВЕРДИТИ ВХІД"
            setOnClickListener { completeTelegramLogin() }
        }
        content.addView(finishLogin, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)))
        authStatus = text("Стан авторизації: не перевірено", 13, muted, false)
        content.addView(authStatus.apply { setPadding(dp(2), dp(8), 0, dp(12)) })

        content.addView(text("Кожен пристрій моніторитиме всі джерела. Резервний пристрій чекатиме заданий час і перевірятиме історію каналу призначення перед публікацією.", 13, muted, false).apply { setPadding(dp(2), dp(10), dp(2), dp(18)) })

        val save = Button(this).apply {
            text = "ЗБЕРЕГТИ НАЛАШТУВАННЯ"
            setTextColor(0xFF07140C.toInt()); setBackgroundColor(green)
            setOnClickListener { saveSettings(saved.deviceId) }
        }
        content.addView(save, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(52)))

        val start = Button(this).apply {
            text = "ЗАПУСТИТИ МОНІТОРИНГ"
            setTextColor(0xFF07140C.toInt()); setBackgroundColor(green)
            setOnClickListener {
                val config = saveSettings(saved.deviceId) ?: return@setOnClickListener
                saveTelegramCredentials() ?: return@setOnClickListener
                val intent = Intent(this@MainActivity, MonitorService::class.java).apply {
                    action = MonitorService.ACTION_START
                    putExtra(MonitorService.EXTRA_ROLE, config.role)
                    putExtra(MonitorService.EXTRA_DELAY, config.backupDelaySeconds)
                    putExtra(MonitorService.EXTRA_GROUPS, config.groups)
                }
                if (Build.VERSION.SDK_INT >= 26) startForegroundService(intent) else startService(intent)
                MonitorService.updateStatus("Запускається моніторинг Telegram")
            }
        }
        content.addView(start, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(52)))

        val stop = Button(this).apply {
            text = "ЗУПИНИТИ"
            setOnClickListener {
                stopService(Intent(this@MainActivity, MonitorService::class.java))
                MonitorService.updateStatus("Моніторинг зупинено")
            }
        }
        content.addView(stop, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)))
        val copyDiagnostics = Button(this).apply {
            text = "СКОПІЮВАТИ ДІАГНОСТИКУ"
            setOnClickListener {
                val diagnostic = MonitorService.diagnosticLog().ifBlank { MonitorService.currentStatus() }
                val clipboard = getSystemService(CLIPBOARD_SERVICE) as ClipboardManager
                clipboard.setPrimaryClip(ClipData.newPlainText("Діагностика", diagnostic))
                Toast.makeText(this@MainActivity, "Діагностику скопійовано", Toast.LENGTH_SHORT).show()
            }
        }
        content.addView(copyDiagnostics, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(48)))

        listOf(
            saveCredentials, requestCode, finishLogin,
            save, start, stop, copyDiagnostics
        ).forEach { outlineButton(it) }

        content.addView(section("ВАЖЛИВО"))
        content.addView(text("Telegram-дані зберігаються зашифрованими ключем Android Keystore. Код входу та пароль 2FA використовуються лише для авторизації й не зберігаються в налаштуваннях.", 13, muted, false))
        root.addView(scroll)
        setContentView(root)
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
        setHintTextColor(muted); inputType = type
    }
    private fun section(value: String) = text(value, 12, green, true).apply { setPadding(dp(2), dp(20), 0, dp(8)) }
    private fun text(value: String, size: Int, color: Int, bold: Boolean) = TextView(this).apply {
        text = value; textSize = size.toFloat(); setTextColor(color)
        if (bold) setTypeface(typeface, android.graphics.Typeface.BOLD)
    }
    private fun outlineButton(button: Button) {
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
