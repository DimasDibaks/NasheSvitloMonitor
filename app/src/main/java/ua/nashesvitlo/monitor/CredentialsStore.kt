package ua.nashesvitlo.monitor

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONObject
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Encrypts Telegram credentials with a key held by Android Keystore. */
object CredentialsStore {
    data class Credentials(val apiId: String, val apiHash: String, val phone: String, val botToken: String)
    private const val PREFS = "secure_telegram_credentials"
    private const val ENTRY = "encrypted"
    private const val KEY_ALIAS = "nashe_svitlo_credentials_key"

    fun save(context: Context, value: Credentials) {
        val json = JSONObject().put("apiId", value.apiId).put("apiHash", value.apiHash)
            .put("phone", value.phone).put("botToken", value.botToken).toString()
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, getKey())
        val encrypted = cipher.doFinal(json.toByteArray(Charsets.UTF_8))
        val packed = JSONObject().put("iv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .put("data", Base64.encodeToString(encrypted, Base64.NO_WRAP)).toString()
        context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putString(ENTRY, packed).apply()
    }

    fun load(context: Context): Credentials? {
        return try {
            val packed = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(ENTRY, null) ?: return null
            val obj = JSONObject(packed)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, getKey(), GCMParameterSpec(128, Base64.decode(obj.getString("iv"), Base64.NO_WRAP)))
            val json = JSONObject(String(cipher.doFinal(Base64.decode(obj.getString("data"), Base64.NO_WRAP)), Charsets.UTF_8))
            Credentials(json.getString("apiId"), json.getString("apiHash"), json.getString("phone"), json.getString("botToken"))
        } catch (_: Exception) { null }
    }

    fun clear(context: Context) { context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().remove(ENTRY).apply() }

    private fun getKey(): SecretKey {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        (store.getKey(KEY_ALIAS, null) as? SecretKey)?.let { return it }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        generator.init(KeyGenParameterSpec.Builder(KEY_ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setRandomizedEncryptionRequired(true).build())
        return generator.generateKey()
    }
}
