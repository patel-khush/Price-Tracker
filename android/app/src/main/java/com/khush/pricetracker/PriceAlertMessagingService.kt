package com.khush.pricetracker

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.net.Uri
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.firestore.FieldValue
import com.google.firebase.firestore.FirebaseFirestore
import com.google.firebase.firestore.SetOptions
import com.google.firebase.messaging.FirebaseMessaging
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage
import java.net.HttpURLConnection
import java.net.URL
import java.text.NumberFormat
import java.util.Currency
import java.util.Locale
import kotlin.math.roundToInt

class PriceAlertMessagingService : FirebaseMessagingService() {

    override fun onNewToken(token: String) {
        super.onNewToken(token)
        syncToken(applicationContext, token)
    }

    override fun onMessageReceived(message: RemoteMessage) {
        super.onMessageReceived(message)
        val data = message.data
        val productId = data["product_id"] ?: data["productId"] ?: "unknown"
        val productTitle = data["title"] ?: message.notification?.title ?: "Price drop"
        val productUrl = data["url"] ?: data["canonical_url"]
        val imageUrl = data["image_url"]
        val currency = data["currency"] ?: "INR"
        val oldPrice = data["old_price"]?.toDoubleOrNull()
        val newPrice = data["new_price"]?.toDoubleOrNull()

        val body = when {
            newPrice != null && oldPrice != null && oldPrice > newPrice -> {
                val pct = ((oldPrice - newPrice) / oldPrice * 100.0).roundToInt()
                "Now ${format(newPrice, currency)} (was ${format(oldPrice, currency)}, -$pct%)"
            }
            newPrice != null -> "Now ${format(newPrice, currency)}"
            else -> message.notification?.body ?: "The price has dropped."
        }

        showNotification(productId, productTitle, body, productUrl, imageUrl)
    }

    private fun showNotification(
        productId: String,
        title: String,
        body: String,
        productUrl: String?,
        imageUrl: String?
    ) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS)
            != PackageManager.PERMISSION_GRANTED
        ) return

        ensureChannel(this)
        val notificationId = productId.hashCode()

        val openApp = PendingIntent.getActivity(
            this,
            notificationId,
            Intent(this, MainActivity::class.java).apply {
                flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP
            },
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )

        val builder = NotificationCompat.Builder(this, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.ic_dialog_info)
            .setContentTitle(title)
            .setContentText(body)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_RECOMMENDATION)
            .setAutoCancel(true)
            .setContentIntent(openApp)

        val bitmap = imageUrl?.let { loadBitmap(it) }
        if (bitmap != null) {
            builder.setLargeIcon(bitmap)
            builder.setStyle(
                NotificationCompat.BigPictureStyle()
                    .bigPicture(bitmap)
                    .bigLargeIcon(null as Bitmap?)
                    .setSummaryText(body)
            )
        } else {
            builder.setStyle(NotificationCompat.BigTextStyle().bigText(body))
        }

        if (!productUrl.isNullOrBlank() && isWebUrl(productUrl)) {
            val buyIntent = PendingIntent.getActivity(
                this,
                notificationId + 1,
                Intent(Intent.ACTION_VIEW, Uri.parse(productUrl)).apply {
                    addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
                },
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
            )
            builder.addAction(android.R.drawable.ic_menu_view, "Buy Now", buyIntent)
        }

        try {
            NotificationManagerCompat.from(this).notify(notificationId, builder.build())
        } catch (_: SecurityException) {
        }
    }

    private fun isWebUrl(url: String): Boolean {
        val scheme = Uri.parse(url).scheme?.lowercase()
        return scheme == "https" || scheme == "http"
    }

    private fun loadBitmap(url: String): Bitmap? {
        if (!isWebUrl(url)) return null
        var connection: HttpURLConnection? = null
        return try {
            connection = (URL(url).openConnection() as HttpURLConnection).apply {
                connectTimeout = 5000
                readTimeout = 5000
                instanceFollowRedirects = true
            }
            connection.inputStream.use { BitmapFactory.decodeStream(it) }
        } catch (_: Exception) {
            null
        } finally {
            connection?.disconnect()
        }
    }

    private fun format(value: Double, currencyCode: String): String = try {
        val nf = NumberFormat.getCurrencyInstance(Locale.getDefault())
        nf.currency = Currency.getInstance(currencyCode)
        nf.format(value)
    } catch (_: Exception) {
        String.format(Locale.getDefault(), "%s %.2f", currencyCode, value)
    }

    companion object {
        const val CHANNEL_ID = "price_drop_alerts"
        private const val PREFS = "price_alert_prefs"
        private const val KEY_PENDING_TOKEN = "pending_fcm_token"

        fun ensureChannel(context: Context) {
            if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
            val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            if (manager.getNotificationChannel(CHANNEL_ID) != null) return
            val channel = NotificationChannel(
                CHANNEL_ID,
                "Price drop alerts",
                NotificationManager.IMPORTANCE_HIGH
            ).apply {
                description = "Alerts when a tracked product's price drops"
                enableVibration(true)
                setShowBadge(true)
            }
            manager.createNotificationChannel(channel)
        }

        /** Fetches the current FCM token and uploads it (also flushes any token saved while signed out). */
        fun syncCurrentToken(context: Context) {
            val app = context.applicationContext
            FirebaseMessaging.getInstance().token.addOnSuccessListener { token ->
                if (!token.isNullOrBlank()) syncToken(app, token)
            }
        }

        fun syncToken(context: Context, token: String) {
            val app = context.applicationContext
            val prefs = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val uid = FirebaseAuth.getInstance().currentUser?.uid
            if (uid == null) {
                prefs.edit().putString(KEY_PENDING_TOKEN, token).apply()
                return
            }
            val payload = hashMapOf<String, Any>(
                "fcm_token" to token,
                "updated_at" to FieldValue.serverTimestamp()
            )
            FirebaseFirestore.getInstance()
                .collection("users")
                .document(uid)
                .set(payload, SetOptions.merge())
                .addOnSuccessListener { prefs.edit().remove(KEY_PENDING_TOKEN).apply() }
                .addOnFailureListener { prefs.edit().putString(KEY_PENDING_TOKEN, token).apply() }
        }
    }
}