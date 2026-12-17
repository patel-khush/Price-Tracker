# Price Tracker (Android + Oracle Cloud + Firebase)

Zero-cost, selective real-time price tracker built with FastAPI + `curl_cffi` on Oracle Cloud Always Free, Firebase Firestore + FCM (Spark Plan), and Kotlin + Jetpack Compose.

## Build Stages
- **Stage 1 (Included):** Directory structure, `.gitignore`, `firebase/firestore.rules`, `backend/requirements.txt`, `backend/.env.example`.
- **Stage 2:** `backend/app/normalizer.py` & `backend/app/scraper.py`
- **Stage 3:** `backend/app/notifier.py`, `backend/app/worker.py`, `backend/app/main.py`
- **Stage 4:** `deploy/setup_oracle_vm.sh`, `deploy/price-tracker.service`, `deploy/nginx_site.conf`
- **Stage 5:** `android/` Gradle files, `AndroidManifest.xml`, and Kotlin source files (place your downloaded `google-services.json` inside `android/app/`).
