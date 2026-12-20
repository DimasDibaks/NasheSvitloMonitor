package ua.nashesvitlo.monitor

import android.app.*
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.content.Context
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.Handler
import android.os.Looper
import android.util.Log
import com.chaquo.python.Python
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

class MonitorService : Service() {
    companion object {
        const val TAG = "NasheMonitor"
        const val ACTION_START = "ua.nashesvitlo.monitor.START"
        const val ACTION_STOP = "ua.nashesvitlo.monitor.STOP"
        const val EXTRA_ROLE = "role"
        const val EXTRA_DELAY = "delay"
        const val EXTRA_GROUPS = "groups"
        private const val CHANNEL_ID = "monitor_status"
        private const val NOTIFICATION_ID = 5101
        private const val MAX_SAME_ERRORS = 10
        private const val MIN_RESTART_INTERVAL_MS = 5 * 60 * 1000L
        private const val PREFS_WATCHDOG = "error_watchdog"
        private const val KEY_LAST_RESTART = "last_restart_ms"
        private var lastErrorKey: String? = null
        private var sameErrorCount = 0
        @Volatile private var lastStatus = "Моніторинг не запущено"
        @Volatile private var internetLost = false
        private val healthErrors = java.util.concurrent.ConcurrentHashMap.newKeySet<String>()
        private val diagnosticEntries = java.util.ArrayDeque<String>()
        @Volatile private var instance: MonitorService? = null

        @JvmStatic
        fun currentStatus(): String = lastStatus

        @JvmStatic
        fun isRunning(): Boolean = instance?.running?.get() == true

        @JvmStatic
        fun diagnosticLog(): String = synchronized(diagnosticEntries) {
            diagnosticEntries.joinToString("\n")
        }

        @JvmStatic
        fun clearDiagnosticLog() {
            synchronized(diagnosticEntries) {
                diagnosticEntries.clear()
            }
        }

        @JvmStatic
        fun logDiagnostic(message: String) {
            val timestamp = java.text.SimpleDateFormat(
                "dd.MM.yyyy HH:mm:ss", java.util.Locale.getDefault()
            ).format(java.util.Date())
            synchronized(diagnosticEntries) {
                diagnosticEntries.addLast("$timestamp | $message")
                while (diagnosticEntries.size > 100) {
                    diagnosticEntries.removeFirst()
                }
            }
            Log.i(TAG, message)
        }

        @JvmStatic
        fun setHealthError(subsystem: String, active: Boolean) {
            if (active) healthErrors.add(subsystem) else healthErrors.remove(subsystem)
            Handler(Looper.getMainLooper()).post {
                MainActivity.updateMonitorStatus(lastStatus)
            }
        }

        @JvmStatic
        fun statusColor(): Int = when {
            healthErrors.any { it != "telegram_connection" } -> 0xFFD32F2F.toInt()
            healthErrors.contains("telegram_connection") && !internetLost -> 0xFFD32F2F.toInt()
            internetLost -> 0xFF28C76F.toInt()
            else -> 0xFF2196F3.toInt()
        }

        @JvmStatic
        fun updateStatus(message: String) {
            val value = message.lowercase()
            if (instance?.stopRequested?.get() == true && !value.contains("зупинено")) return
            val connectionLost =
                value.contains("інтернет або з'єднання з telegram відсутнє") ||
                value.contains("з'єднання telegram-бота відсутнє") ||
                value.contains("не вдалося підключитися до telegram") ||
                value.contains("недоступне") ||
                value.contains("connectionerror") ||
                value.contains("disconnected") ||
                value.contains("cannot send requests") ||
                value.contains("network") ||
                value.contains("socket") ||
                value.contains("timeout") ||
                value.contains("connection reset") ||
                value.contains("connection refused")

            if (value.startsWith("помилка:")) {
                healthErrors.add("service")
            } else {
                healthErrors.remove("service")
            }

            val displayMessage = when {
                internetLost -> "Інету ліхтар!"
                connectionLost -> "Проблема з'єднання з Telegram"
                else -> message
            }
            lastStatus = displayMessage

            val timestamp = java.text.SimpleDateFormat(
                "dd.MM.yyyy HH:mm:ss", java.util.Locale.getDefault()
            ).format(java.util.Date())
            synchronized(diagnosticEntries) {
                diagnosticEntries.addLast("$timestamp | $message")
                while (diagnosticEntries.size > 100) {
                    diagnosticEntries.removeFirst()
                }
            }
            Log.i(TAG, message)
            trackRepeatedErrors(message, value)
            Handler(Looper.getMainLooper()).post {
                instance?.updateNotification(
                    when {
                        !isRunning() || value.contains("зупинено") ->
                            "Моніторинг не працює!"
                        internetLost -> "Інету ліхтар!"
                        else -> "Моніторинг працює!"
                    },
                    isRunning() && !value.contains("зупинено")
                )
                MainActivity.updateMonitorStatus(displayMessage)
            }
        }

        /** Normalizes an error so the same error with a different retry delay counts as identical. */
        private fun errorKey(message: String): String =
            message.replace(Regex("\\s*Наступна спроба через.*$"), "").trim()

        /** Counts identical errors in a row; restarts the app when the limit is reached. */
        @Synchronized
        private fun trackRepeatedErrors(message: String, lowerValue: String) {
            val recovered = lowerValue.contains("з'єднання з telegram відновлено") ||
                lowerValue.contains("інтернет відновлено") ||
                lowerValue.contains("моніторинг працює") ||
                lowerValue.contains("зупинено")
            if (recovered) {
                lastErrorKey = null
                sameErrorCount = 0
                return
            }
            if (!lowerValue.contains("помилка")) return
            // Без інтернету перезапуск не допоможе, тому такі помилки не рахуємо.
            if (internetLost) {
                lastErrorKey = null
                sameErrorCount = 0
                return
            }

            val key = errorKey(message)
            if (key == lastErrorKey) sameErrorCount++ else { lastErrorKey = key; sameErrorCount = 1 }
            if (sameErrorCount < MAX_SAME_ERRORS) return

            lastErrorKey = null
            sameErrorCount = 0
            val service = instance ?: return
            if (service.stopRequested.get()) return
            service.restartAfterRepeatedErrors(key)
        }
    }

    private fun hasValidatedInternet(): Boolean {
        val manager = getSystemService(ConnectivityManager::class.java) ?: return false
        val network = manager.activeNetwork ?: return false
        val capabilities = manager.getNetworkCapabilities(network) ?: return false
        return capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) &&
            capabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED)
    }


    private var networkCallbackRegistered = false
    private val networkStatusHandler = Handler(Looper.getMainLooper())
    private val networkStatusRefresh = Runnable {
        refreshInternetStatus()
    }

    private fun scheduleNetworkStatusRefresh() {
        networkStatusHandler.removeCallbacks(networkStatusRefresh)
        networkStatusHandler.postDelayed(networkStatusRefresh, 500)
    }

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: android.net.Network) {
            scheduleNetworkStatusRefresh()
        }

        override fun onLost(network: android.net.Network) {
            scheduleNetworkStatusRefresh()
        }

        override fun onCapabilitiesChanged(
            network: android.net.Network,
            capabilities: NetworkCapabilities
        ) {
            scheduleNetworkStatusRefresh()
        }
    }

    private fun registerNetworkMonitoring() {
        if (networkCallbackRegistered) return
        val manager = getSystemService(ConnectivityManager::class.java) ?: return
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
                manager.registerDefaultNetworkCallback(networkCallback)
            } else {
                val request = android.net.NetworkRequest.Builder()
                    .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                    .build()
                manager.registerNetworkCallback(request, networkCallback)
            }
            networkCallbackRegistered = true
            refreshInternetStatus()
            Log.i(TAG, "Незалежний моніторинг інтернету запущено")
        } catch (e: Exception) {
            Log.e(TAG, "Не вдалося запустити моніторинг інтернету", e)
        }
    }

    private fun unregisterNetworkMonitoring() {
        if (!networkCallbackRegistered) return
        try {
            getSystemService(ConnectivityManager::class.java)
                ?.unregisterNetworkCallback(networkCallback)
        } catch (e: Exception) {
            Log.w(TAG, "Помилка зупинки моніторингу інтернету", e)
        }
        networkCallbackRegistered = false
    }

    @Synchronized
    private fun refreshInternetStatus() {
        val lost = !hasValidatedInternet()
        if (internetLost == lost) return

        internetLost = lost
        val status = if (lost) "Інету ліхтар!" else "Моніторинг працює!"
        lastStatus = status
        try {
            networkExecutor.execute {
                try {
                    TelegramRuntime.updateInternetStatus(!lost)
                } catch (e: Exception) {
                    Log.w(TAG, "Не вдалося передати стан інтернету в Python", e)
                }
            }
        } catch (_: RejectedExecutionException) {
            Log.d(TAG, "Передавання стану мережі пропущено: сервіс зупиняється")
        }
        Handler(Looper.getMainLooper()).post {
            updateNotification(status)
            MainActivity.updateMonitorStatus(status)
        }
    }

    private val networkExecutor = Executors.newSingleThreadExecutor { runnable ->
        Thread(runnable, "NasheSvitloNetwork").apply { isDaemon = true }
    }
    private val running = AtomicBoolean(false)
    private val stopRequested = AtomicBoolean(false)
    @Volatile private var monitorThread: Thread? = null
    @Volatile private var notificationState = "Моніторинг не працює"

    override fun onCreate() {
        super.onCreate()
        instance = this
        Log.i(TAG, "onCreate: сервіс створено")
        if (Build.VERSION.SDK_INT >= 26) {
            val manager = getSystemService(NotificationManager::class.java)
            val statusChannel = NotificationChannel(
                CHANNEL_ID, "Стан моніторингу",
                NotificationManager.IMPORTANCE_LOW
            )
            manager.createNotificationChannel(statusChannel)
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        Log.i(TAG, "onStartCommand: action=${intent?.action}, startId=$startId")
        if (intent?.action == ACTION_STOP) {
            requestMonitorStop()
            return START_NOT_STICKY
        }
        if (intent?.action == ACTION_START) {
            stopRequested.set(false)
            healthErrors.clear()
            lastStatus = "Моніторинг запускається"
        }
        val config = SettingsStore.load(this)
        val role = intent?.getIntExtra(EXTRA_ROLE, config.role) ?: config.role
        val delay = intent?.getLongExtra(EXTRA_DELAY, config.backupDelaySeconds) ?: config.backupDelaySeconds
        val groups = intent?.getStringExtra(EXTRA_GROUPS) ?: config.groups
        startForeground(NOTIFICATION_ID, notification(notificationState))
        registerNetworkMonitoring()

        if (running.compareAndSet(false, true)) {
            monitorThread = Thread({ Log.i(TAG, "Потік моніторингу запущено"); runMonitor(role, delay, groups) }, "NasheSvitloMonitor").also { it.start() }
        }
        return START_STICKY
    }

    private fun runMonitor(role: Int, delay: Long, groupsText: String) {
        Log.i(TAG, "Перевірка налаштувань і Telegram")
        try {
            val credentials = CredentialsStore.load(this)
                ?: throw IllegalStateException("Спочатку збережи Telegram-дані в розділі авторизації.")
            val apiId = credentials.apiId.toLongOrNull()
                ?: throw IllegalStateException("API ID має бути числом.")
            Log.i(TAG, "Дані облікового запису прочитані; авторизацію перевірить Python після підключення")

            val settings = SettingsStore.load(this)
            val sources = settings.sourceChannels.split(Regex("[\\r\\n,;]+" )).map { it.trim() }.filter { it.isNotEmpty() }
            val groups = groupsText.split(Regex("[,;\\s]+" )).map { it.trim() }.filter { it.isNotEmpty() }
            if (sources.isEmpty()) throw IllegalStateException("Не вказані канали-джерела.")
            if (groups.isEmpty()) throw IllegalStateException("Не вказані групи для моніторингу.")
            updateNotification("Telegram підключається · групи: ${groups.joinToString(", ")}")
            TelegramRuntime.startMonitor(
                apiId, credentials.apiHash, credentials.botToken, credentials.phone,
                sources, settings.targetChannel, role, delay, groups
            )
        } catch (e: Exception) {
            Log.e(TAG, "ПОМИЛКА MONITOR SERVICE", e)
            running.set(false)
            val message = if (stopRequested.getAndSet(false)) {
                "Зупинено"
            } else {
                "Помилка: ${e.message ?: e.javaClass.simpleName}"
            }
            updateStatus(message)
            updateNotification(message, message != "Зупинено" && !message.startsWith("Помилка:"))
            stopForeground(STOP_FOREGROUND_REMOVE)
            stopSelf()
            return
        }
        running.set(false)
        if (stopRequested.getAndSet(false)) {
            updateStatus("Зупинено")
            updateNotification("Зупинено", false)
            stopForeground(STOP_FOREGROUND_REMOVE)
        } else {
            stopForeground(STOP_FOREGROUND_REMOVE)
        }
        stopSelf()
    }

    private fun restartAfterRepeatedErrors(errorText: String) {
        val prefs = getSharedPreferences(PREFS_WATCHDOG, MODE_PRIVATE)
        val now = System.currentTimeMillis()
        val last = prefs.getLong(KEY_LAST_RESTART, 0L)
        if (now - last < MIN_RESTART_INTERVAL_MS) {
            Log.w(TAG, "Watchdog: перезапуск пропущено (останній був менш ніж 5 хв тому)")
            return
        }
        prefs.edit().putLong(KEY_LAST_RESTART, now).commit()
        Log.w(TAG, "Watchdog: $MAX_SAME_ERRORS однакових помилок підряд, перезапуск. Помилка: $errorText")

        val intent = Intent(this, MonitorService::class.java).setAction(ACTION_START)
        val pending = if (Build.VERSION.SDK_INT >= 26) {
            PendingIntent.getForegroundService(this, 5102, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        } else {
            PendingIntent.getService(this, 5102, intent, PendingIntent.FLAG_UPDATE_CURRENT)
        }
        val alarm = getSystemService(Context.ALARM_SERVICE) as AlarmManager
        alarm.set(AlarmManager.RTC_WAKEUP, now + 3000, pending)
        // Повний перезапуск процесу (разом із вбудованим Python); сервіс START_STICKY також піднімається системою.
        android.os.Process.killProcess(android.os.Process.myPid())
    }

    private fun requestMonitorStop() {
        if (!running.get()) return
        stopRequested.set(true)
        Thread({
            repeat(60) {
                if (!running.get()) return@Thread
                try {
                    if (Python.isStarted()) {
                        val accepted = Python.getInstance()
                            .getModule("telegram_engine")
                            .callAttr("stop_monitor").toBoolean()
                        if (accepted) return@Thread
                    }
                } catch (e: Exception) {
                    Log.w(TAG, "Очікування запуску Python для зупинки", e)
                }
                try {
                    Thread.sleep(500)
                } catch (_: InterruptedException) {
                    return@Thread
                }
            }
            Log.w(TAG, "Не вдалося передати команду зупинки Python")
        }, "NasheSvitloStop").apply {
            isDaemon = true
            start()
        }
    }

    @Suppress("DEPRECATION")
    private fun notification(
        message: String,
        ongoing: Boolean = true
    ): Notification {
        val builder = if (Build.VERSION.SDK_INT >= 26) {
            Notification.Builder(this, CHANNEL_ID)
        } else {
            Notification.Builder(this)
        }
        val openAppIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
        }
        val openAppPendingIntent = PendingIntent.getActivity(
            this,
            0,
            openAppIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or
                (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
        )
        return builder.setSmallIcon(android.R.drawable.stat_notify_sync)
            .setContentTitle("Nashe Svitlo Monitor")
            .setColor(0xFF9C27B0.toInt())
            .setContentText(message)
            .setStyle(Notification.BigTextStyle().bigText(message))
            .setOnlyAlertOnce(true)
            .setOngoing(ongoing)
            .setAutoCancel(false)
            .setPriority(Notification.PRIORITY_LOW)
            .setContentIntent(openAppPendingIntent)
            .build()
    }

    private fun updateNotification(message: String, ongoing: Boolean = true) {
        notificationState = message
        startForeground(NOTIFICATION_ID, notification(notificationState, ongoing))
    }

    override fun onDestroy() {
        Log.i(TAG, "onDestroy: сервіс зупиняється")
        networkStatusHandler.removeCallbacks(networkStatusRefresh)
        unregisterNetworkMonitoring()
        networkExecutor.shutdown()
        stopMonitorAndSelfIfRunning()
        if (instance === this) instance = null
        super.onDestroy()
    }

    private fun stopMonitorAndSelfIfRunning() {
        if (running.get()) {
            try {
                if (Python.isStarted()) Python.getInstance().getModule("telegram_engine").callAttr("stop_monitor")
            } catch (_: Exception) { }
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null
}
