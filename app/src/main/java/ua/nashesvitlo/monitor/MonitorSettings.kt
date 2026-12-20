package ua.nashesvitlo.monitor

import android.content.Context
import java.util.UUID

data class MonitorSettings(
    val role: Int = ROLE_PRIMARY,
    val backupDelaySeconds: Long = 10L,
    val sourceChannels: String = "@esvitlo_kyiv_ua\nhttps://t.me/my_test_1234567890",
    val targetChannel: String = "https://t.me/nashe_svitlo",
    val groups: String = "51",
    val deviceId: String = ""
) {
    companion object {
        const val ROLE_PRIMARY = 0
        const val ROLE_BACKUP = 1
    }
}

object SettingsStore {
    private const val PREFS = "monitor_settings"

    fun load(context: Context): MonitorSettings {
        val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        var id = p.getString("device_id", null)
        if (id.isNullOrBlank()) {
            id = UUID.randomUUID().toString()
            p.edit().putString("device_id", id).apply()
        }
        return MonitorSettings(
            role = p.getInt("role", MonitorSettings.ROLE_PRIMARY),
            backupDelaySeconds = p.getLong("delay", 10L),
            sourceChannels = p.getString("sources", "@esvitlo_kyiv_ua\nhttps://t.me/my_test_1234567890") ?: "",
            targetChannel = p.getString("target", "https://t.me/nashe_svitlo") ?: "",
            groups = p.getString("groups", "51") ?: "51",
            deviceId = id
        )
    }

    fun save(context: Context, settings: MonitorSettings) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putInt("role", settings.role)
            .putLong("delay", settings.backupDelaySeconds)
            .putString("sources", settings.sourceChannels)
            .putString("target", settings.targetChannel)
            .putString("groups", settings.groups)
            .putString("device_id", settings.deviceId)
            .apply()
    }


    fun setMonitoringEnabled(context: Context, enabled: Boolean) {
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
            .putBoolean("monitoring_enabled", enabled)
            .apply()
    }

    fun isMonitoringEnabled(context: Context): Boolean {
        return context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            .getBoolean("monitoring_enabled", false)
    }
}
