# Web Screen Share (Python + Browser)

Aplikasi berbagi layar (*screen sharing*) ringan berbasis Python untuk Windows yang bisa ditonton langsung melalui browser lewat Internet menggunakan **Server Relay WebSocket** dan proteksi **Room ID + PIN**.

## Fitur Utama
- **Viewer Berbasis Browser**: Penonton tidak perlu instal aplikasi apa pun—cukup buka link di Chrome/Edge/Safari/HP.
- **Relay WebSocket Lewat Internet**: Menggunakan koneksi keluar (*outbound WebSocket*) sehingga aman melewati NAT/router tanpa perlu *port forwarding* jika memakai tunnel atau server cloud.
- **Proteksi Room ID & PIN**: Setiap sesi dilindungi PIN acak 6 digit. Link dengan `#pin=...` menyimpan PIN di *URL hash* sisi klien agar tidak tercatat di log HTTP server.
- **Kontrol Viewer**: Mode *Fit to Screen* / *1:1*, Jeda tampilan, Ambil Screenshot PNG, dan Layar Penuh (*Fullscreen*).
- **Host GUI & CLI**: Tersedia antarmuka desktop Windows (`host_app.py`) maupun mode terminal (`--cli`), lengkap dengan pilihan monitor, resolusi maksimum, FPS, dan kualitas JPEG.

## Struktur Proyek
- `relay_server.py` — Server Relay WebSocket & Web UI (FastAPI + Uvicorn)
- `host_app.py` — Aplikasi Host Windows (GUI Tkinter & mode CLI)
- `screen_capturer.py` — Modul *screen capture* dan kompresi JPEG (`mss` + `Pillow`)
- `static/` — Halaman Web Viewer (`index.html`, `style.css`, `app.js`)
- `tests/test_relay.py` — Pengujian otomatis server relay

## Cara Instalasi
```powershell
cd "C:\Users\Andar P. M\.gemini\antigravity\scratch\web-screen-share"
.\.venv\Scripts\activate
pip install -r requirements.txt
```

## Cara Menjalankan

### Opsi A: Uji Coba Lokal / Satu Jaringan (LAN)
1. Jalankan aplikasi Host GUI:
   ```powershell
   .\.venv\Scripts\python.exe host_app.py
   ```
2. Centang **"Jalankan Relay Server Lokal di Port 8000"**.
3. Klik **Mulai Berbagi Layar**.
4. Klik **Salin Link Penonton**, lalu buka di browser (`http://localhost:8000/?room=...#pin=...`).

### Opsi B: Berbagi Lewat Internet (Pakai Cloudflare Tunnel Gratis)
1. Jalankan `relay_server.py` (atau centang *Relay Server Lokal* di `host_app.py`):
   ```powershell
   .\.venv\Scripts\python.exe relay_server.py --port 8000
   ```
2. Buka terminal lain dan ekspos port `8000` ke internet dengan `cloudflared` (atau `ngrok http 8000`):
   ```powershell
   cloudflared tunnel --url http://localhost:8000
   ```
3. Salin URL HTTPS yang diberikan (misalnya `https://acak-nama.trycloudflare.com`).
4. Di aplikasi `host_app.py`, masukkan URL tersebut pada kolom **URL Server Relay** (otomatis terhubung via `wss://`), lalu klik **Mulai Berbagi Layar**.
5. Kirimkan link penonton ke siapa saja di internet.

### Opsi C: Deploy Relay Server Gratis di Render (URL Permanen)
File konfigurasi Render sudah disiapkan: `render.yaml`, `requirements-relay.txt`, dan `.gitignore`.
1. Push folder proyek ini ke repositori GitHub kamu (`.venv/` otomatis diabaikan oleh `.gitignore`).
2. Buka dashboard **Render** (`render.com`), pilih **New → Blueprint** (atau **Web Service**), lalu hubungkan ke repo GitHub tersebut.
3. Render akan otomatis membaca `render.yaml` (`pip install -r requirements-relay.txt` dan `uvicorn relay_server:app --host 0.0.0.0 --port $PORT`).
4. Setelah status *Live*, salin URL publiknya (misalnya `https://web-screen-share-relay.onrender.com`) lalu masukkan ke kolom **URL Server Relay** di `host_app.py`.
   *(Jika server gratis Render sedang tidur, `host_app.py` otomatis membangunkannya selama ~30–60 detik sebelum menyambungkan stream.)*

## Menjalankan Pengujian
```powershell
.\.venv\Scripts\pytest.exe -v
```
