# Evaluasi Awal Issue #4: Diagnosis Pemborosan Usage Otomatis Lintas Project, Engine, dan Model

> **Status dokumen:** Penilaian teknis awal (*developer evaluation deliverable*) untuk direview pada OpenBill Issue #4. Dokumen ini **bukan kontrak implementasi final** dan tidak mengunci keputusan desain yang belum disetujui. Tidak ada perubahan kode produksi (`*.py`, `*.js`, `*.css`, atau test) yang dilakukan bersama dokumen ini.

---

## 1. Ringkasan Eksekutif & Status Evaluasi

OpenBill saat ini (`SCHEMA_VERSION = 3`, `PRICING_VERSION = "2026-12-28.2"`) sudah memiliki fondasi telemetri yang kuat untuk ingestion multi-engine, normalisasi harga berbasis tanggal efektif, pemisahan tagihan API vs *plan-equivalent*, pacing hibrida di level akun/window, serta sinkronisasi Hub (dengan catatan gap privasi pada payload kuota — lihat §2.1 dan §5.3). Namun, OpenBill **belum memiliki lapisan diagnosis pemborosan** (belum ada endpoint `/api/diagnostics` atau `/api/anomalies`, belum ada deteksi *anomaly*, *loop*, *retry*, *context growth*, maupun *quota attribution*).

**Kesimpulan kelayakan utama:**
1. **Layak secara bertahap (Zero-LLM first):** Mayoritas nilai praktis diagnosis dapat dicapai menggunakan aturan deterministik dan statistik sederhana (0 panggilan LLM tambahan), dimulai dari kolom kanonis yang *sudah ada* di SQLite sebelum mengubah parser atau skema.
2. **Prasyarat mutlak adalah *capability & nullability hygiene* di seluruh 5 parser:** Saat ini tidak hanya Antigravity Desktop yang memetakan field **tidak tersedia (*unavailable*)** menjadi `0` (mis. `reasoning_tokens=0` dan `cache_write_tokens=0`), tetapi parser lain juga mengoersi field yang hilang menjadi `0` melalui `safe_int` (mis. `openbill/parsers/claude.py:180`, `openbill/parsers/codex.py:400-404`). Metrik efisiensi mentah berisiko menghasilkan kesimpulan palsu jika hal ini tidak diperbaiki di **kelima parser** lebih dulu.
3. **Batas epistemik harus dijaga ketat:** Tanpa label kualitas/keberhasilan tugas (*outcome*), sistem **tidak boleh mengklaim kausalitas pemborosan**. Modul yang rawan *false positive* seperti *Model Efficiency Analytics* dan *Reasoning Efficiency Analyzer* harus berstatus *descriptive-only*, dan atribusi kuota *shared pool* tidak boleh membagi delta kuota secara proporsional token mentah seolah-olah fakta eksak.
4. **Pemisahan identitas penagihan wajib eksplisit:** Setiap metrik dan diagnosis wajib memisahkan `engine`, `provider`, `model`, `account`, `billing_mode`, dan `quota_group`. Contoh kritis: model Claude yang dijalankan melalui **Antigravity tidak mengonsumsi kuota langganan Claude Code**.

---

## 2. Audit Fondasi & Gap Analisis terhadap Kode OpenBill Saat Ini

### 2.1 Fondasi OpenBill Saat Ini (Baseline)

| Komponen | Referensi Kode | Kemampuan Saat Ini | Gap untuk Diagnosis Issue #4 |
| :--- | :--- | :--- | :--- |
| **Skema & Storage** | `openbill/schema.py:10`, `openbill/storage.py:36-59`, `openbill/storage.py:72-313` | `SCHEMA_VERSION = 3`; kolom ekspor kanonis `_CANONICAL_EXPORT_COLS`; tabel `usage_events`, `usage_event_observations`, `pushed_events`, `local_rate_limits`, `quota_cache`, `quota_history`. | Belum ada pemisahan null vs `0` untuk field *unavailable*, belum ada tabel sidecar untuk *tool calls*, *error*, *turn duration*, atau *context window*. |
| **Agregasi & Efisiensi Dasar** | `openbill/aggregator.py:234`, `:1270-1303`, `:1318-1342`, `:1389-1390`, `:1505-1583` | `select_events` kanonis (`:234`), breakdown `efforts` per model (`:1270-1303`), `cacheHitPercent`, `avgTokensPerTurn`, pemisahan API-vs-plan & budget. | Belum ada agregasi berbasis tren (*baseline drift*), distribusi persentil, *session-level waste flags*, atau deteksi *spike*. |
| **Pricing & Multiplier** | `openbill/pricing.py:19`, `:451-470` | Tarif *effective-dated*, *long-context cliff*, cache write 5m/1h, off-peak UTC DeepSeek, multiplier `speed` / `service_tier` / `inference_geo`. | `speed`, `service_tier`, dan `inference_geo` **dipakai saat parsing lalu dibuang** (tidak dipersistensikan ke SQLite/ekspor), sehingga analisis biaya *tier* pasca-ingest tidak akurat. |
| **Pacing** | `openbill/pacing.py:124-377` | Pacing hibrida 4-tier murni (*zero-I/O*) di level akun/window. | Hanya beroperasi pada akun/window agregat; belum mampu mengaitkan percepatan burn rate ke project, sesi, atau model spesifik. |
| **Quota Probes** | `openbill/quotas.py:77-79`, `:932-960`, `:1242-1298`, `:1498-1501`, `:1514-1528`, `:1839`, `:1896`, `:1907`, `:1912` | Lock per-agent (`AGY_PROBE_LOCK`, `CODEX_PROBE_LOCK`), CLI probe Antigravity (`agy remote-control status` & `agy usage --json`), Codex (`app-server`), Claude (`stream-json`), opsional OpenCode (`GET /api/experimental/usage/limits`), cache SQLite, TTL & cooldown (`live_probe_ttl_sec` di `:1521`). | Tidak menyimpan histori atribusi lintas project saat beberapa sesi berjalan paralel pada satu *shared pool*; error mentah probe (`last_error`, `str(exc)[:140]` di `:1498-1501`) masih diteruskan ke `staleError`/`note`. |
| **Hub Sync & Privasi** | `openbill/pusher.py:162-163`, `:188-191`, `:265-269` | Menghapus `project_path` (`:162-163`, `:265-269`), gzip incremental push, atomic `replaceBatchId`; tidak mengirim prompt, teks thinking, argumen tool, atau kredensial. | **Gap privasi nyata:** `openbill/pusher.py:188-191` melampirkan payload kuota penuh (termasuk `staleError`/`note` yang dapat memuat `str(exc)[:140]` dari `openbill/quotas.py:1498-1501`, `:1839`, `:1896`, `:1907`, `:1912`, serta label email akun) ke push Hub. Selain itu belum ada skema ringkasan diagnostik agregat yang disetujui untuk Hub. |
| **API Server** | `openbill/server.py` | Menyajikan metrik agregat usage & quota eksisting. | Belum memiliki endpoint `/api/diagnostics` atau `/api/anomalies`. |

### 2.2 Temuan Empiris Log Mentah 5 Engine vs. Parser Saat Ini

Audit langsung terhadap log lokal dan parser OpenBill mengungkap beberapa fakta penting—termasuk **jawaban atas pertanyaan terbuka `thinking_tokens` pada Antigravity**:

| Engine | Parser | Sudah Diekstrak | Dibuang / Tidak Dipersistensikan | Field Mentah Tersedia tetapi Belum Dibaca |
| :--- | :--- | :--- | :--- | :--- |
| **Antigravity** | `openbill/parsers/antigravity.py:262`, `:276-277`, `:342-406`, `:494`, `:496-502`, `:597`, `:635-637` | Memindai direktori brain Antigravity & Antigravity CLI (`:276-277`); dedup fork via hash prefiks Merkle. | `reasoning_tokens=0` (`:637`) dan `cache_write=0` / `cache_write_tokens=0` (`:597`, `:635`) di-hardcode (mencampuradukkan *unavailable* dengan nol terukur). | **Temuan empiris `thinking_tokens`:** output JSON terstruktur *headless* `agy` CLI (`--output-format json`) memancarkan `"thinking_tokens": <int>`, sedangkan `transcript.jsonl` desktop **hanya menyimpan teks `thinking: str`** tanpa integer token. **Catatan parser:** saat ini **belum ada parser OpenBill yang membaca stdout JSON *headless* `agy`** (parser hanya membaca `transcript.jsonl`). Selain itu inspeksi `tool_calls` untuk atribusi path dibatasi `idx < 45` (`:494`), dan field `error` diabaikan (`:496-502`). |
| **Claude Code** | `openbill/parsers/claude.py:41`, `:69-85`, `:131-137`, `:146-147`, `:161-162`, `:180`, `:184-191`, `:241`, `:250-251` | `output_tokens_details.thinking_tokens` → `reasoning_tokens` (namun nilai hilang dikoersi `0` via `safe_int` di `:180`), cache write 5m/1h, `reasoning_effort`, `costUSD`. | `speed`, `service_tier`, `inference_geo` (`:189-191`) dipakai saat kalkulasi biaya lalu dibuang. | `attributionMcpServer`, `attributionMcpTool`, `isSidechain`, `parentUuid`, `sourceToolAssistantUUID`, `thinkingDurationMs`, `toolDenialKind`, `mcpOutputReplaced`, `server_tool_use` (baris non-usage dilewati pada `:69-85`). |
| **Codex** | `openbill/parsers/codex.py:400-404`, `:465`, `:534-536`, `:555`, `:565`, `:623`, `:633-643`, `:662-672`, `:681-684`, `:900-911` | `.jsonl` & `.jsonl.zst`, `cache_write_input_tokens`, `cached_input_tokens`, `reasoning_output_tokens` (nilai hilang dikoersi `0` via `safe_int` di `:400-404`), `payload.rate_limits`, `codex_counter_reset`. | `service_tier` / `speed` (`:633-643`) dipakai lalu dibuang. | `info.model_context_window`, `custom_tool_call`, `function_call`, `turn_aborted` (dilewati pada `:465`). |
| **OpenCode** | `openbill/parsers/opencode.py:180-198`, `:234-299`, `:335-353`, `:386-387`, `:392` | `tokens.{input, output, reasoning, total, cache.read, cache.write}` (normalisasi reasoning disjoint), `cost_usd`/`cost_source` (`:335-353`, `:386-387`), `reasoning_effort` (`variant` di `:392`), filter clone fork kausal. | — | `parentID`, `agent`, `mode`, `finish`, `summary`. |
| **Oh-My-Pi (OMP)** | `openbill/parsers/ohmypi.py:128-129`, `:140-144`, `:159-168`, `:183-184` | `usage.{input, output, cacheRead, cacheWrite, reasoningTokens, cost.total}`, `thinkingLevel`/`effort`. | — | `contextSnapshot`, `isError`, `errorId`, `errorStatus`, `stopReason`, `toolName`, `toolCallId`, `duration`, `ttft`. |

> **Catatan bukti teredaksi (`thinking_tokens` pada *headless* `agy` CLI):** diamati langsung dari output JSON terstruktur CLI (`--output-format json`) dengan struktur `"usage": {"input_tokens": ..., "output_tokens": ..., "thinking_tokens": <int>, "cache_read_tokens": ...}`. Sampel lokal telah diredaksi tanpa identitas akun atau konten prompt. **Belum ada parser di OpenBill yang mengonsumsi stdout JSON *headless* `agy` ini**; saat ini ingestion Antigravity hanya membaca `transcript.jsonl`.

---

## 3. Provider Capability Matrix & Batas Generalisasi

Keterangan status:
- **Measured** — dibaca langsung dari log/event terstruktur sebagai angka terukur (angka `0` bermakna benar-benar nol).
- **Unavailable** — secara pasti diketahui **tidak disediakan/diekspos** oleh sumber data atau format log tersebut; **wajib direpresentasikan sebagai `null` / flag ketidaktersediaan**, bukan `0`.
- **Unknown** — kehadiran atau semantik metrik **tidak dapat ditentukan** (berbeda dari `Unavailable` yang pasti tidak ada; selaras dengan `billing_mode="unknown"` di kode OpenBill).
- **Estimated / Inferred** — diturunkan dari katalog harga, heuristik, atau model korelasi; harus selalu diberi label sumbernya.

| Engine / Sumber | Token In/Out | Cache Read | Cache Write (5m/1h) | Reasoning Tokens | Cost (`cost_usd`) | Tool / Error / Abort | Context Window | Rate Limit / Quota |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Antigravity (Desktop `transcript.jsonl`)** | Measured | Measured | Unavailable (`0` saat ini adalah *bug nullability*) | Unavailable (hanya teks `thinking: str`) | Estimated (API-equiv) | Measured di log mentah, **diabaikan** parser (`idx>=45` / `error`) | Unavailable | Measured via CLI `agy usage --json` |
| **Antigravity (Headless `agy` CLI JSON)** | Measured | Measured | **Unknown** | **Measured** (`thinking_tokens` teramati di stdout JSON; **belum diingest parser OpenBill**) | Estimated (API-equiv) | **Unknown** | **Unknown** | Measured via CLI `agy usage --json` |
| **Claude Code** | Measured | Measured | Measured (5m/1h terpisah) | Measured (`output_tokens_details.thinking_tokens`) | Measured (`costUSD`) / Estimated fallback | Measured di log mentah, **dilewati** parser | Unavailable / Inferred dari batas model | Measured via `stream-json` `get_usage` |
| **Codex** | Measured | Measured | Measured (`cache_write_input_tokens`) | Measured (`reasoning_output_tokens`) | Estimated (API-equiv) | Measured di log mentah, **dilewati** parser | Measured (`info.model_context_window`) | Measured via `payload.rate_limits` & `app-server` |
| **OpenCode** | Measured | Measured | Measured (`cache.write`) | Measured (disjoint) | Measured (`cost`) / Estimated fallback | Unavailable / parsial (`finish`) | Unavailable | Opsional (Go endpoint) / Unavailable |
| **Oh-My-Pi (OMP)** | Measured | Measured | Measured (`cacheWrite`) | Measured (`reasoningTokens`) | Measured (`cost.total`) / Estimated fallback | Measured di log mentah, **diabaikan** parser | Measured sebagian (`contextSnapshot`) | Measured via OMP DB (jika ada) |
| **Model / Provider Tidak Dikenal (*Graceful Degradation*)** | Measured (jika diekspos parser) | **Unknown** kecuali diekspos eksplisit | **Unknown** kecuali diekspos eksplisit | **Unknown** kecuali diekspos eksplisit | **Unpriced / Unknown** (tidak boleh menebak tarif) | **Unknown** | **Unknown** | **Unknown** |

### Aturan Pemisahan Metrik & Batas Epistemik (Wajib)
1. **Empat domain nilai tidak boleh dicampur:**
   - *Token counts* (volume komputasi mentah).
   - *Actual billed API cost* — **hanya** biaya yang dilaporkan langsung oleh provider (`cost_source` dari provider, mis. `provider`/`reported`). Catatan kritis: `billing_mode="api"` dengan `cost_source="estimated"` (seperti yang dapat ditetapkan Codex pada `openbill/parsers/codex.py:662-672`) **wajib tetap diklasifikasikan sebagai *API-equivalent estimate***, bukan *actual billed cost*.
   - *API-equivalent estimate* (nilai hipotetis berbasis katalog harga, termasuk seluruh sesi langganan `billing_mode="plan"` dan sesi `billing_mode="api"` dengan `cost_source="estimated"` — bukan tagihan riil yang dikonfirmasi provider).
   - *Subscription quota* (persentase/window rate limit dari provider).
2. **Pemisahan dimensi identitas kuota:** Setiap agregasi dan diagnosis harus mengunci tuple `(engine, provider, model, account, billing_mode, quota_group)`. Secara khusus, **penggunaan model Claude melalui Antigravity tidak memotong kuota langganan Claude Code** dan tidak boleh digabung dalam satu pool kuota.
3. **Aturan *graceful degradation* (`Unavailable` & `Unknown`):** Jika field berstatus `Unavailable` (mis. `reasoning_tokens` pada Antigravity Desktop atau `cache_write` pada format yang pasti tidak mengeksposnya), modul diagnosis terkait wajib mengembalikan status `not_supported` / `insufficient_data` — **dilarang** menampilkan `0%` yang menyesatkan sebagai "sangat efisien". Jika field berstatus **`Unknown`**, sistem **dilarang** menerbitkan klaim efisiensi maupun pemborosan, dan wajib menampilkan **coverage gap** secara eksplisit.
4. **Aturan atribusi *shared pool*:** Saat dua atau lebih project berjalan paralel pada satu `quota_group`, sistem **tidak boleh** membagi delta kuota secara proporsional token mentah sebagai kebenaran eksak. Output wajib dipisah menjadi tiga komponen: (a) **measured pool delta**, (b) **estimated attribution** (dengan rentang ketidakpastian/metode), dan (c) **unexplained portion** (termasuk kemungkinan pemakaian dari perangkat/klien lain).

---

## 4. Penilaian Kelayakan 13 Modul Diagnosis (Issue #4 Bagian B)

> **Catatan konsolidasi:** Daftar 13 modul pada Issue #4 memiliki beberapa tumpang tindih konseptual. Penggabungan (*Merge*) dan pelabelan *Descriptive-Only* di bawah ini bertujuan menekan kompleksitas pemeliharaan serta mencegah klaim kausal palsu tanpa label kualitas hasil (*outcome*).

| # | Modul (Issue #4) | Kelayakan | Rekomendasi | Data Tersedia Saat Ini? | 0-LLM? | Risiko False Positive & Privasi |
| :-: | :--- | :--- | :--- | :--- | :-: | :--- |
| 1 | **Token & Cost Baseline / Anomaly Detection** | Tinggi | **Build Phase 1** (wajib *adaptive baseline* *rolling median/MAD* + *minimum sample size gate*) | Ya (`usage_events` kanonis) | Ya | Sedang: lonjakan sah (migrasi besar/refactor) dapat memicu alert jika baseline terlalu pendek; diatasi dengan *rolling median/MAD* dan batas sampel minimum. Privasi aman (agregat angka). |
| 2 | **Cache Efficiency Diagnostics** | Tinggi | **Build Phase 1** | Ya (`cache_read`, `cache_write`, 5m/1h pada sebagian engine) | Ya | Sedang: harus mengabaikan engine dengan `cache_write` *unavailable* (Antigravity). Privasi aman. |
| 3 | **Context Growth & Long-Context Cliff Monitor** | Tinggi | **Build Phase 1** | Ya (input+cache per turn + threshold `pricing.py`; `model_context_window` baru ada di Phase 2) | Ya | Rendah-Sedang: tidak mengetahui apakah konteks besar memang dibutuhkan oleh tugas. Privasi aman. |
| 4 | **Pricing Tier / Multiplier Waste (`speed`, `service_tier`, `inference_geo`)** | Tinggi | **Build Phase 2** | Belum dipersistensikan (dibuang saat parse di Claude & Codex) | Ya | Rendah setelah field dipersistensikan; tetap *descriptive* karena kecepatan ekstra bisa disengaja pengguna. Privasi aman. |
| 5 | **Duplicate / Fork / Replay Accounting Audit** | Tinggi | **Merge** ke *Data Integrity / Hygiene Check* (Phase 1) | Sebagian (`data_quality_flags`, Merkle dedup Antigravity, fork filter OpenCode) | Ya | Rendah: ini lebih tepat sebagai audit integritas akuntansi daripada "pemborosan LLM". Privasi aman. |
| 6 | **Burn-Rate & Pacing Attribution (Account → Project/Model)** | Sedang-Tinggi | **Build Phase 1** (overlay deskriptif di atas `pacing.py`; wajib aturan 3-bagian pada *shared pool*) | Ya (`pacing.py` + `usage_events` per window) | Ya | Sedang: burn rate tinggi belum tentu boros jika mendekati deadline atau kuota akan segera reset. **Wajib menegakkan pemisahan tiga bagian** (*measured pool delta*, *estimated attribution*, *unexplained portion*) saat beberapa project/node berbagi satu pool — dilarang membagi delta kuota secara proporsional token mentah sebagai kebenaran eksak. Privasi aman. |
| 7 | **Tool Call / MCP Overhead Analyzer** | Sedang | **Build Phase 2** (butuh ekstraksi sidecar tanpa argumen) | Belum dibaca parser (`tool_calls`, `attributionMcp*`, `function_call`, `toolName`) | Ya | Tinggi jika tanpa konteks hasil tool. **Risiko privasi tinggi jika argumen/output tool ikut disimpan** — wajib *metadata-only* (nama tool/server & hitungan). |
| 8 | **Retry / Error / Abort Storm Detector** | Tinggi | **Build Phase 2** (sidecar metadata error/status) | Belum dibaca parser (`error`, `turn_aborted`, `toolDenialKind`, `isError`, `stopReason`) | Ya | Rendah untuk pola *repeated identical error/abort*. **Risiko privasi tinggi** jika string error mentah dikirim ke Hub — wajib kode/kategori error saja. |
| 9 | **Idle / Cold-Cache & Session Fragmentation Detector** | Sedang | **Merge** ke **Modul #2 (Cache Efficiency Diagnostics)** | Ya (`ts_ms`, `session_id`, `cache_write_5m/1h`) | Ya | Sedang: jeda alami kerja manusia memicu TTL cache habis; tampilkan sebagai faktor penjelas cache miss, bukan kesalahan pengguna. |
| 10 | **Model Efficiency Analytics** | Rendah-Sedang (sebagai diagnosis) | **Descriptive-Only** (Phase 1) | Ya (`model`, token, `cost_usd`, `cost_source`) | Ya | **Sangat tinggi** jika mengklaim model X "lebih boros" dari model Y tanpa metrik keberhasilan/kualitas tugas. Hanya layak menampilkan perbandingan biaya/token deskriptif. |
| 11 | **Reasoning Efficiency Analyzer** | Rendah-Sedang (sebagai diagnosis) | **Descriptive-Only** (Phase 1 parsial; Phase 2 untuk `agy` CLI) | Sebagian (Claude, Codex, OpenCode, OMP, `agy` CLI; **Unavailable** di Antigravity Desktop) | Ya | **Sangat tinggi** jika menyamakan `reasoning_tokens` tinggi dengan pemborosan. Tugas sulit memang butuh reasoning panjang; tanpa *outcome*, cukup rasio deskriptif. |
| 12 | **Quota Attribution Engine (Shared Pool)** | Rendah (eksak) / Sedang (heuristik) | **Defer** (eksperimental Phase 2/3, wajib label estimasi) | Parsial (`quota_history` + `usage_events`) | Ya | **Kritis:** pembagian kuota proporsional token mentah saat sesi paralel di satu pool tidak valid sebagai fakta eksak (bobot kuota internal provider tidak dipublikasikan dan bisa ada klien lain). Wajib memisahkan *measured delta*, *estimated attribution*, dan *unexplained portion*. |
| 13 | **Rule-Based Advisor / Actionable Recommendations** | Sedang | **Build Phase 3** (setelah baseline & false-positive tervalidasi) | Bergantung output Phase 1–2 | Ya | Tinggi jika rekomendasi terlalu agresif (*alert fatigue*). Sebaiknya *opt-in*, berbasis ambang yang dapat dikonfigurasi, dan mencantumkan bukti angka + keterbatasan. |

---

## 5. Audit Overhead, Efek Samping Probe & Privasi

### 5.1 Efek Samping & Jaminan 0-LLM Probe
Berdasarkan audit `openbill/quotas.py`, seluruh probe kuota yang digunakan OpenBill terbagi sebagai berikut:
- **Antigravity — identitas akun:** `agy remote-control status` (`openbill/quotas.py:932-960`) — *status-command only* (perilaku 0-inferensi LLM belum terjamin lintas versi CLI mendatang; **memerlukan verifikasi berkala per versi CLI**).
- **Antigravity — kuota:** `agy usage --json`.
- **Codex:** `app-server` `account/rateLimits/read`.
- **Claude:** `stream-json` `get_usage` dengan `skip_behaviors: True` (`openbill/quotas.py:1242-1292`).
- **OpenCode (opsional):** `GET /api/experimental/usage/limits` (`openbill/quotas.py:1294-1298`).

> **Catatan kehati-hatian:** Karena perilaku flag CLI milik provider dapat berubah pada rilis baru, proyek tetap memerlukan **uji regresi berkala per versi CLI** (memastikan tidak ada side-effect kuota, inferensi tersembunyi, atau *hang* setelah upgrade engine).

### 5.2 Perilaku Saat 4 Project Paralel (Laptop 16 GB & VPS)
- Probe kuota berjalan **per-agent, bukan per-project**.
- Eksekusi diserialisasi oleh lock (`AGY_PROBE_LOCK`, `CODEX_PROBE_LOCK` di `openbill/quotas.py:77-79`), di-cache di SQLite `quota_cache`, dan dibatasi oleh `live_probe_ttl_sec` (`openbill/quotas.py:1521`) serta mekanisme cooldown (`openbill/quotas.py:1514-1528`).
- Artinya, menjalankan 4 project paralel **tidak mengalikan jumlah proses probe**.
- **Risiko overhead lokal utama:** konsumsi RAM/CPU *cold-start* dari proses `agy` CLI apabila TTL probe disetel terlalu agresif pada laptop 16 GB. Pada VPS, agregasi diagnosis *zero-LLM* bersifat ringan (SQLite read-only/batch).

### 5.3 Batas Privasi Lokal vs. Hub (Termasuk Gap Saat Ini)
- **Gap privasi saat ini di jalur Hub (wajib ditutup):** ketika probe gagal, `openbill/quotas.py:1498-1501` menyimpan `str(exc)[:140]` sebagai `last_error`, yang kemudian diteruskan ke field `staleError` / `note` pada kartu kuota (`openbill/quotas.py:1839`, `:1896`, `:1907`, `:1912`). Selanjutnya, `openbill/pusher.py:188-191` melampirkan payload kuota penuh (termasuk `staleError`/`note` dan label email akun) ke push Hub. Sebelum kontrak privasi Hub dapat disebut aman, **`staleError` dan `note` wajib disanitasi** (hanya kode/kategori error) dan **paparan identitas akun (label email) wajib direview** (mis. hashing/alias atau *opt-in*).
- **Yang boleh ada di lokal (metadata sidecar Phase 2):** jumlah `tool_calls` per nama tool/server MCP, status/kode error yang telah dinormalisasi (bukan stacktrace/pesan mentah), durasi/TTFT numerik, ukuran `model_context_window`, serta atribut `speed`/`service_tier`/`inference_geo`.
- **Yang dilarang disimpan di sidecar diagnosis maupun dikirim ke Hub:** teks prompt, teks *thinking*, argumen/output tool, source code, kredensial, string error mentah (`last_error`/`staleError` tak tersanitasi), serta `project_path` (dihapus pada `openbill/pusher.py:162-163`, `:265-269`).
- **Sinkronisasi Hub:** hanya kirim ringkasan diagnostik agregat teranonimisasi melalui jalur push existing (`replaceBatchId`, gzip incremental) setelah sanitasi payload kuota dan kontrak skema disetujui.

---

## 6. Usulan Prioritas Bertahap (Phased Roadmap) & Strategi Validasi

### 6.1 Roadmap Bertahap

| Fase | Fokus Utama | Perubahan Skema / Parser? | Deliverable Utama |
| :--- | :--- | :--- | :--- |
| **Phase 0: Fondasi Capability & Nullability** | Perbaiki representasi `0` vs `unavailable` vs `unknown` (`null` / capability flags per engine & sumber log) di **seluruh 5 parser** (termasuk koersi `safe_int` pada `claude.py:180`, `codex.py:400-404`, dan hardcode `0` pada `antigravity.py:597`, `:635-637`); dokumentasikan tuple `(engine, provider, model, account, billing_mode, quota_group)`; tutup gap sanitasi `staleError`/`note` pada push Hub. | Minimal (flag/nullability di **5 parser** + kontrak capability + sanitasi payload Hub) | Registry kapabilitas lintas 5 parser + status `Unknown`; audit & perbaikan koersi `0` di Antigravity, Claude, Codex, OpenCode, dan OMP; sanitasi `staleError`/`note` & review eksposur email akun di `pusher.py`; dukungan opsional pembacaan `thinking_tokens` pada stdout JSON *headless* `agy`. |
| **Phase 1: Zero-Parser-Change Diagnostics** | Diagnosis deterministik hanya dari kolom `usage_events` dan `quota_history` yang sudah tersedia + endpoint read-only lokal; wajib *adaptive baseline* (*rolling median/MAD*) + *minimum sample size gate*. | Tidak ada perubahan tabel inti | Baseline & anomaly detection dengan *rolling median/MAD* dan *minimum sample size gate* (#1), Cache efficiency + session fragmentation (#2 + #9), Context growth & long-context cliff (#3), Data integrity/fork audit (#5), Burn-rate attribution overlay dengan pemisahan 3-bagian untuk *shared pool* (#6), serta panel *descriptive-only* (#10, #11). |
| **Phase 2: Additive Sidecar / Schema Diagnostics** | Ekstraksi metadata yang saat ini dibuang atau dilewati parser ke tabel sidecar aditif yang *privacy-safe*. | Ya (aditif, kompatibel mundur) | Persistensi `speed`/`service_tier`/`inference_geo` (#4), metadata tool/MCP tanpa argumen (#7), kode error/abort/retry (#8), `model_context_window` Codex/OMP, serta eksperimen berlabel *estimated* untuk atribusi kuota (#12). |
| **Phase 3: Rule-Based Advisor & Integrasi Opsional** | Rekomendasi *opt-in* berbasis aturan yang sudah tervalidasi minim *false positive*, plus antarmuka konsumsi opsional untuk orkestrator eksternal (mis. TRIAD). | Tidak wajib mengubah parser | Rule-based advisor (#13), ambang yang dapat dikonfigurasi pengguna, serta kontrak API read-only opsional bagi konsumen seperti TRIAD. |

### 6.2 Matriks Validasi (Sesuai Kebutuhan Issue #4)

| Dimensi Validasi | Metode Uji | Kriteria Lulus Minimum |
| :--- | :--- | :--- |
| **Akurasi Nullability & Capability** | Fixture sintetis 5 engine + 1 provider tidak dikenal | Field *unavailable* tidak pernah tampil sebagai `0` atau `0% efisiensi`; model tidak dikenal masuk status `unpriced` / `not_supported`. |
| **Pemisahan Pool Kuota & Biaya** | Kasus uji Claude via Antigravity vs Claude Code; API vs plan | Penggunaan Claude di Antigravity tidak pernah tercampur ke `quota_group` Claude Code; API-equiv selalu berlabel estimasi. |
| **Batas Atribusi Shared Pool** | Skenario 2+ project paralel + perubahan kuota eksternal | Output memisahkan *measured pool delta*, *estimated attribution*, dan *unexplained portion*; jumlah tidak memaksa 100% atribusi eksak. |
| **False Positive & Kalibrasi** | Replay historis sesi nyata lintas tugas (refactor besar, sesi riset, jeda istirahat) | Kasus yang ditandai *anomaly* menyertakan angka pembanding & catatan batas epistemik; tidak ada klaim kausal "boros" tanpa bukti error/retry deterministik. |
| **Overhead & Concurrency** | Simulasi 4 project paralel pada laptop 16 GB | Tidak ada penggandaan proses probe kuota; eksekusi agregasi diagnosis tidak memblokir UI atau ingestion. |
| **Privasi (Local vs Hub)** | Inspeksi payload ekspor/push dengan fixture berisi prompt, thinking, dan error rahasia | 0 kemunculan teks prompt, thinking, argumen tool, string error mentah, atau `project_path` pada payload Hub. |
| **Regresi CLI Probe** | Smoke test per versi baru CLI provider (Claude/Codex/Antigravity) | Tetap 0 panggilan inferensi LLM dan tidak mengalami *hang* / *timeout* tak tertangani. |

---

## 7. Keputusan Terbuka untuk Review Developer

Sebelum menulis kode implementasi, enam keputusan berikut perlu disepakati bersama:

1. **Strategi `null` vs `0` di `usage_events` (Phase 0):** Apakah kolom `reasoning_tokens` dan `cache_write_tokens` diubah menjadi *nullable* (dengan migrasi skema ke `SCHEMA_VERSION = 4`), atau tetap `INTEGER NOT NULL DEFAULT 0` tetapi dilengkapi bitmask/flag `data_quality_flags` (mis. `reasoning_unavailable`, `cache_write_unavailable`) untuk menjaga kompatibilitas mundur Hub?
2. **Lingkup awal `agy` CLI JSON:** Apakah pembacaan field `"thinking_tokens"` pada output *headless* `agy` CLI masuk ke Phase 0/1 bersama parser desktop, atau dipisah sebagai PR terpisah agar format CLI terstabilisasi lebih dulu?
3. **Skema sidecar Phase 2 vs perluasan tabel utama:** Apakah metadata baru (`service_tier`, `speed`, `inference_geo`, `model_context_window`, kode error, ringkasan tool/MCP) disimpan di tabel sidecar terpisah agar tidak membebani `_CANONICAL_EXPORT_COLS`, atau sebagian (khususnya `service_tier`/`speed`/`inference_geo` yang memengaruhi harga) ditambahkan langsung ke `usage_events`?
4. **Batas tampilan publik untuk modul *Descriptive-Only*:** Apakah dashboard akan menyembunyikan *Model Efficiency* dan *Reasoning Efficiency* di balik tab analitik terpisah agar pengguna tidak salah mengartikannya sebagai "skor pemborosan"?
5. **Kebijakan sinkronisasi Hub untuk diagnosis:** Apakah hasil diagnosis tetap **100% lokal-only** pada iterasi pertama, atau hanya mengirim *counter* anomali agregat (tanpa detail sesi/error) ke Hub?
6. **Nilai numerik ambang & TTL default:** Berapa nilai numerik default untuk jendela *adaptive baseline* (*rolling median/MAD*, mis. 7 hari vs 14 hari), angka pasti *minimum sample size gate* (sebagai parameter dari mekanisme wajib Phase 1), dan `live_probe_ttl_sec` aman untuk laptop 16 GB?
