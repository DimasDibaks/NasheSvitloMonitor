package ua.nashesvitlo.monitor

import com.chaquo.python.Python
import com.chaquo.python.PyObject

/** Small Kotlin bridge to the embedded Telethon runtime. */
object TelegramRuntime {
    @Volatile private var internetAvailable = true

    private fun module() = Python.getInstance().getModule("telegram_engine")

    fun telethonVersion(): String = module().callAttr("telethon_version").toString()

    fun requestLoginCode(apiId: Long, apiHash: String, phone: String): PyObject =
        module().callAttr("request_login_code", apiId, apiHash, phone)

    fun finishLogin(apiId: Long, apiHash: String, phone: String, code: String = "", password: String = ""): PyObject =
        module().callAttr("finish_login", apiId, apiHash, phone, code, password)

    fun isUserAuthorized(apiId: Long, apiHash: String): Boolean =
        module().callAttr("session_authorized", apiId, apiHash).toBoolean()

    private fun pythonList(values: List<String>): PyObject {
        val result = Python.getInstance().getBuiltins().callAttr("list")
        values.forEach { result.callAttr("append", it) }
        return result
    }

    fun updateInternetStatus(available: Boolean) {
        internetAvailable = available
        try {
            MonitorService.logDiagnostic("KOTLIN BRIDGE: internetAvailable=$available")
            if (!Python.isStarted()) {
                MonitorService.logDiagnostic("KOTLIN BRIDGE: Python ще не запущено")
                return
            }
            module().callAttr("update_internet_status", available)
            MonitorService.logDiagnostic("KOTLIN BRIDGE: сигнал передано в Python")
        } catch (e: Exception) {
            MonitorService.logDiagnostic("KOTLIN BRIDGE ERROR: ${e.message}")
            throw e
        }
    }

    /** Blocking call: always execute from a dedicated service thread. */
    fun startMonitor(
        apiId: Long,
        apiHash: String,
        botToken: String,
        phone: String,
        sources: List<String>,
        target: String,
        role: Int,
        backupDelaySeconds: Long,
        groups: List<String>
    ) {
        MonitorService.logDiagnostic("KOTLIN START: початковий стан інтернету=$internetAvailable")
        module().callAttr("update_internet_status", internetAvailable)
        module().callAttr(
            "start_monitor", apiId, apiHash, botToken, phone,
            pythonList(sources), target, role, backupDelaySeconds, pythonList(groups)
        )
    }
}
