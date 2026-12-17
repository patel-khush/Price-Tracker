package com.khush.pricetracker

import android.net.Uri
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** Base URL of the backend (Nginx + Certbot on <ORACLE_PUBLIC_IP>.sslip.io). Replace the IP with your own. */
const val BASE_URL: String = "https://127.0.0.1.sslip.io"

class ApiException(val statusCode: Int, message: String) : IOException(message)

data class WatchResponse(
    val productId: String,
    val title: String,
    val imageUrl: String,
    val currency: String,
    val currentPrice: Double?,
    val inStock: Boolean,
    val pollTier: String
)

class ApiService(
    baseUrl: String = BASE_URL,
    private val client: OkHttpClient = defaultClient()
) {
    private val root: String = baseUrl.trimEnd('/')
    private val jsonType = "application/json; charset=utf-8".toMediaType()

    suspend fun addWatch(
        idToken: String,
        url: String,
        targetPrice: Double?,
        isPriority: Boolean
    ): WatchResponse {
        val body = JSONObject().apply {
            put("url", url)
            put("target_price", targetPrice ?: JSONObject.NULL)
            put("is_priority", isPriority)
        }
        val request = Request.Builder()
            .url("$root/api/v1/watch")
            .header("Authorization", "Bearer $idToken")
            .header("Accept", "application/json")
            .post(body.toString().toRequestBody(jsonType))
            .build()
        val json = execute(request)
        return WatchResponse(
            productId = json.optString("product_id"),
            title = json.optString("title"),
            imageUrl = json.optString("image_url"),
            currency = json.optString("currency"),
            currentPrice = if (json.isNull("current_price") || !json.has("current_price")) null
            else json.getDouble("current_price"),
            inStock = json.optBoolean("in_stock", true),
            pollTier = json.optString("poll_tier", "standard")
        )
    }

    suspend fun removeWatch(idToken: String, productId: String) {
        val request = Request.Builder()
            .url("$root/api/v1/watch/${Uri.encode(productId)}")
            .header("Authorization", "Bearer $idToken")
            .header("Accept", "application/json")
            .delete()
            .build()
        execute(request)
    }

    private suspend fun execute(request: Request): JSONObject = withContext(Dispatchers.IO) {
        client.newCall(request).execute().use { response ->
            val raw = response.body?.string().orEmpty()
            if (!response.isSuccessful) {
                throw ApiException(response.code, extractDetail(raw, response.code))
            }
            if (raw.isBlank()) JSONObject() else try {
                JSONObject(raw)
            } catch (e: Exception) {
                JSONObject()
            }
        }
    }

    private fun extractDetail(raw: String, code: Int): String {
        val fallback = "Request failed (HTTP $code)"
        if (raw.isBlank()) return fallback
        return try {
            val json = JSONObject(raw)
            val detail = json.opt("detail")
            when {
                detail == null || detail == JSONObject.NULL -> fallback
                detail is String -> detail.ifBlank { fallback }
                else -> detail.toString()
            }
        } catch (e: Exception) {
            fallback
        }
    }

    companion object {
        fun defaultClient(): OkHttpClient = OkHttpClient.Builder()
            .connectTimeout(15, TimeUnit.SECONDS)
            .readTimeout(75, TimeUnit.SECONDS)
            .writeTimeout(30, TimeUnit.SECONDS)
            .build()
    }
}