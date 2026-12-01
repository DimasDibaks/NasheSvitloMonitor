package ua.nashesvitlo.monitor

import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import java.security.MessageDigest

/**
 * Device-local failover logic. Each device monitors the same sources.
 * The backup waits, then asks its authenticated user session to inspect
 * the destination channel before sending. No central coordinator is used.
 *
 * A Telegram adapter must implement Destination and Sender using the
 * user's existing Telethon-equivalent client and the publishing bot.
 */
interface Destination {
    suspend fun alreadyContains(normalizedText: String): Boolean
}

interface Sender {
    suspend fun send(text: String)
}

data class IncomingPost(
    val sourceChatId: Long,
    val sourceMessageId: Int,
    val text: String
)

class FailoverPublisher(
    private val settings: MonitorSettings,
    private val destination: Destination,
    private val sender: Sender
) {
    suspend fun publish(post: IncomingPost, outgoingMessages: List<String>) {
        if (settings.role == MonitorSettings.ROLE_BACKUP) {
            delay(settings.backupDelaySeconds.coerceIn(1L, 3600L) * 1000L)
        }

        for (message in outgoingMessages) {
            val normalized = normalize(message)
            if (destination.alreadyContains(normalized)) continue
            try {
                sender.send(message)
            } catch (e: CancellationException) {
                throw e
            }
        }
    }

    private fun normalize(value: String): String = value
        .replace('\u00A0', ' ')
        .replace(Regex("\\s+"), " ")
        .trim()

    companion object {
        /** Stable event fingerprint for local logs and future reconciliation. */
        fun fingerprint(post: IncomingPost): String {
            val raw = "${post.sourceChatId}:${post.sourceMessageId}:${post.text}"
            val bytes = MessageDigest.getInstance("SHA-256").digest(raw.toByteArray(Charsets.UTF_8))
            return bytes.take(12).joinToString("") { "%02x".format(it) }
        }
    }
}
