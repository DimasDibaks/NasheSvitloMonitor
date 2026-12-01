package ua.nashesvitlo.monitor

import com.chaquo.python.Python
import com.chaquo.python.PyObject

/** Small Kotlin bridge to the embedded Telethon runtime. */
object TelegramRuntime {
    private fun module() = Python.getInstance().getModule("telegram_engine")

    fun telethonVersion(): String = module().callAttr("telethon_version").toString()

    fun requestLoginCode(apiId: Long, apiHash: String, phone: String): PyObject =
        module().callAttr("request_login_code", apiId, apiHash, phone)

    fun finishLogin(apiId: Long, apiHash: String, phone: String, code: String = "", password: String = ""): PyObject =
        module().callAttr("finish_login", apiId, apiHash, phone, code, password)

    fun isUserAuthorized(apiId: Long, apiHash: String): Boolean =
        module().callAttr("session_authorized", apiId, apiHash).toBoolean()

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
        module().callAttr(
            "start_monitor", apiId, apiHash, botToken, phone,
            sources, target, role, backupDelaySeconds, groups
        )
    }
}
