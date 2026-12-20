package ua.nashesvitlo.monitor

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.os.Build
import android.util.Log

class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent?) {
        if (intent?.action != Intent.ACTION_BOOT_COMPLETED) return

        if (!SettingsStore.isMonitoringEnabled(context)) {
            Log.i("NasheMonitor", "Автозапуск пропущено: моніторинг був вимкнений")
            return
        }

        val config = SettingsStore.load(context)
        val serviceIntent = Intent(context, MonitorService::class.java).apply {
            action = MonitorService.ACTION_START
            putExtra(MonitorService.EXTRA_ROLE, config.role)
            putExtra(MonitorService.EXTRA_DELAY, config.backupDelaySeconds)
            putExtra(MonitorService.EXTRA_GROUPS, config.groups)
        }

        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(serviceIntent)
            } else {
                context.startService(serviceIntent)
            }
            Log.i("NasheMonitor", "Запит автозапуску моніторингу після перезавантаження")
        } catch (e: Exception) {
            Log.e("NasheMonitor", "Не вдалося запустити моніторинг після перезавантаження", e)
        }
    }
}
