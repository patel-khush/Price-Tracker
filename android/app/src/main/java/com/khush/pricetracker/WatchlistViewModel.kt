package com.khush.pricetracker

import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.google.firebase.auth.FirebaseAuth
import com.google.firebase.auth.FirebaseUser
import com.google.firebase.firestore.DocumentSnapshot
import com.google.firebase.firestore.FieldValue
import com.google.firebase.firestore.FirebaseFirestore
import com.google.firebase.firestore.ListenerRegistration
import com.google.firebase.messaging.FirebaseMessaging
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.channels.BufferOverflow
import kotlinx.coroutines.flow.MutableSharedFlow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharedFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asSharedFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.launch
import kotlinx.coroutines.tasks.await

data class WatchItem(
    val productId: String,
    val canonicalUrl: String,
    val title: String,
    val imageUrl: String,
    val currency: String,
    val initialPrice: Double?,
    val currentPrice: Double?,
    val targetPrice: Double?,
    val alertEnabled: Boolean,
    val isPriority: Boolean,
    val inStock: Boolean
)

class WatchlistViewModel : ViewModel() {

    private val auth: FirebaseAuth = FirebaseAuth.getInstance()
    private val db: FirebaseFirestore = FirebaseFirestore.getInstance()
    private val api = ApiService()

    private val _items = MutableStateFlow<List<WatchItem>>(emptyList())
    val items: StateFlow<List<WatchItem>> = _items.asStateFlow()

    private val _messages = MutableSharedFlow<String>(
        extraBufferCapacity = 16,
        onBufferOverflow = BufferOverflow.DROP_OLDEST
    )
    val messages: SharedFlow<String> = _messages.asSharedFlow()

    private data class WatchDoc(
        val productId: String,
        val canonicalUrl: String,
        val title: String,
        val imageUrl: String,
        val currency: String,
        val initialPrice: Double?,
        val targetPrice: Double?,
        val alertEnabled: Boolean,
        val isPriority: Boolean,
        val createdAtMillis: Long
    )

    private data class LiveProduct(
        val currentPrice: Double?,
        val inStock: Boolean
    )

    // All of the following are only touched on the main thread.
    private val watches = LinkedHashMap<String, WatchDoc>()
    private val live = HashMap<String, LiveProduct>()
    private val productListeners = HashMap<String, ListenerRegistration>()
    private var watchesListener: ListenerRegistration? = null

    init {
        viewModelScope.launch {
            val user = try {
                ensureSignedIn()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Throwable) {
                _messages.tryEmit("Sign-in failed: ${e.message ?: "unknown error"}")
                return@launch
            }
            try {
                registerFcmToken(user.uid)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Throwable) {
                _messages.tryEmit("Could not register for notifications: ${e.message ?: "unknown error"}")
            }
            startListening(user.uid)
        }
    }

    fun addWatch(
        url: String,
        targetPrice: Double?,
        isPriority: Boolean,
        onDone: (Throwable?) -> Unit
    ) {
        viewModelScope.launch {
            try {
                val token = idToken()
                val response = api.addWatch(token, url.trim(), targetPrice, isPriority)
                _messages.tryEmit(
                    if (response.title.isNotBlank()) "Now tracking: ${response.title}" else "Now tracking product"
                )
                onDone(null)
            } catch (e: CancellationException) {
                throw e
            } catch (e: Throwable) {
                onDone(e)
            }
        }
    }

    fun removeWatch(productId: String) {
        viewModelScope.launch {
            try {
                val token = idToken()
                api.removeWatch(token, productId)
                _messages.tryEmit("Removed from watchlist")
            } catch (e: CancellationException) {
                throw e
            } catch (e: Throwable) {
                _messages.tryEmit("Could not remove item: ${e.message ?: "unknown error"}")
            }
        }
    }

    fun setAlertEnabled(productId: String, enabled: Boolean) {
        viewModelScope.launch {
            try {
                val uid = ensureSignedIn().uid
                db.collection("users").document(uid)
                    .collection("watches").document(productId)
                    .update("alert_enabled", enabled)
                    .await()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Throwable) {
                _messages.tryEmit("Could not update alert: ${e.message ?: "unknown error"}")
            }
        }
    }

    override fun onCleared() {
        watchesListener?.remove()
        watchesListener = null
        productListeners.values.forEach { it.remove() }
        productListeners.clear()
        super.onCleared()
    }

    private suspend fun ensureSignedIn(): FirebaseUser {
        auth.currentUser?.let { return it }
        val result = auth.signInAnonymously().await()
        return result.user ?: throw IllegalStateException("Anonymous sign-in returned no user")
    }

    private suspend fun idToken(): String {
        val user = ensureSignedIn()
        return user.getIdToken(false).await().token
            ?: throw IllegalStateException("Could not obtain ID token")
    }

    private suspend fun registerFcmToken(uid: String) {
        val token = FirebaseMessaging.getInstance().token.await()
        val data = hashMapOf<String, Any>(
            "fcm_token" to token,
            "updated_at" to FieldValue.serverTimestamp()
        )
        db.collection("users").document(uid)
            .set(data, com.google.firebase.firestore.SetOptions.merge())
            .await()
    }

    private fun startListening(uid: String) {
        watchesListener?.remove()
        watchesListener = db.collection("users").document(uid)
            .collection("watches")
            .addSnapshotListener { snapshot, error ->
                if (error != null) {
                    _messages.tryEmit("Watchlist sync error: ${error.message ?: "unknown error"}")
                    return@addSnapshotListener
                }
                if (snapshot == null) return@addSnapshotListener

                val next = LinkedHashMap<String, WatchDoc>()
                for (doc in snapshot.documents) {
                    val parsed = parseWatch(doc) ?: continue
                    next[parsed.productId] = parsed
                }
                watches.clear()
                watches.putAll(next)
                syncProductListeners(next.keys)
                publish()
            }
    }

    private fun syncProductListeners(wanted: Set<String>) {
        val stale = productListeners.keys.filter { it !in wanted }
        for (id in stale) {
            productListeners.remove(id)?.remove()
            live.remove(id)
        }
        for (id in wanted) {
            if (productListeners.containsKey(id)) continue
            productListeners[id] = db.collection("products").document(id)
                .addSnapshotListener { snap, err ->
                    if (err != null) {
                        _messages.tryEmit("Price sync error: ${err.message ?: "unknown error"}")
                        return@addSnapshotListener
                    }
                    if (snap != null && snap.exists()) {
                        live[id] = LiveProduct(
                            currentPrice = snap.getNumber("current_price")?.toDouble(),
                            inStock = snap.getBoolean("in_stock") ?: true
                        )
                    } else {
                        live.remove(id)
                    }
                    publish()
                }
        }
    }

    private fun parseWatch(doc: DocumentSnapshot): WatchDoc? {
        if (!doc.exists()) return null
        val productId = doc.getString("product_id")?.takeIf { it.isNotBlank() } ?: doc.id
        return WatchDoc(
            productId = productId,
            canonicalUrl = doc.getString("canonical_url").orEmpty(),
            title = doc.getString("title").orEmpty(),
            imageUrl = doc.getString("image_url").orEmpty(),
            currency = doc.getString("currency").orEmpty(),
            initialPrice = doc.getNumber("initial_price")?.toDouble(),
            targetPrice = doc.getNumber("target_price")?.toDouble(),
            alertEnabled = doc.getBoolean("alert_enabled") ?: true,
            isPriority = doc.getBoolean("is_priority") ?: false,
            createdAtMillis = doc.getTimestamp("created_at")?.toDate()?.time ?: Long.MAX_VALUE
        )
    }

    private fun publish() {
        _items.value = watches.values
            .sortedByDescending { it.createdAtMillis }
            .map { w ->
                val p = live[w.productId]
                WatchItem(
                    productId = w.productId,
                    canonicalUrl = w.canonicalUrl,
                    title = w.title,
                    imageUrl = w.imageUrl,
                    currency = w.currency,
                    initialPrice = w.initialPrice,
                    currentPrice = p?.currentPrice,
                    targetPrice = w.targetPrice,
                    alertEnabled = w.alertEnabled,
                    isPriority = w.isPriority,
                    inStock = p?.inStock ?: true
                )
            }
    }
}