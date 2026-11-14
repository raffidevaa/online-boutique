# Panduan Implementasi Adaptasi TNR STRATUS

Repository: https://github.com/raffidevaa/online-boutique  
Basis review: commit `8392ee5a3392de9b2a2bd385d4b145fb4523b8ae`  
Status: implementasi MVP; unit test dan uji Compose terbatas dilakukan. Klaim undo dibatasi pada konfigurasi yang diperiksa.

## Tujuan dan dasar

Pengendali transaksi pada tahap mitigation mengambil checkpoint sebelum tindakan, menjalankan satu pergantian image yang diizinkan, memeriksa fungsi setelahnya, lalu commit atau undo ke checkpoint. Undo deterministik tanpa LLM. Ini adalah **adaptasi prinsip TNR** dari [paper STRATUS](https://papers.nips.cc/paper_files/paper/2025/file/47a6e9e2c3019f13ad94a0f259fe4970-Paper-Conference.pdf) (§3.1, §4.1, §4.2) dan [repository STRATUS](https://github.com/xlab-uiuc/stratus). Batas satu tindakan per transaksi adalah keputusan proyek; paper memakai `K=20` berdasarkan evaluasi empiris.

Sebelum mengubah struktur, baca `AGENTS.md` dan `research/docs/ARCHITECTURE.md`. Penelitian memakai Python dan Docker Compose, tanpa Kubernetes. Source Online Boutique upstream tidak diubah. Diagnosis read-only, sedangkan remediation recommendation tetap `execution_allowed=false`.

## Lingkup dan istilah

MVP mengizinkan `replace_service_image(service, image_alias)` bagi `currencyservice` dan `checkoutservice`, melalui katalog kandidat controller. Image bebas dan shell command tidak diterima. Restart arbitrer, volume, database, network, Pumba, resource limit, dan state aplikasi di luar checkpoint ditunda. Service lain baru dapat diaktifkan setelah katalog, checkpoint, dan oracle tervalidasi.

| Istilah | Arti |
| --- | --- |
| Healthy baseline | Kondisi normal sebelum fault. |
| Incident state | Kondisi saat fault aktif. |
| Transaction checkpoint | Kondisi aktual tepat sebelum tindakan agen; dapat memuat fault. |
| Undo transaksi | Kembali ke checkpoint transaksi. |
| Cleanup eksperimen | Kembali ke baseline setelah hasil transaksi dicatat. |

Pemulihan image dan konfigurasi terukur tidak membuktikan seluruh state aplikasi identik. Gangguan sementara, efek checkout uji, dan state di luar checkpoint tetap menjadi keterbatasan.

## Alur transaksi

1. Periksa enable flag, allowlist, lock, batas percobaan, kandidat lokal, image lama lokal, serta kemampuan rekonstruksi state.
2. Ambil oracle `pre`, lalu checkpoint aktual. Jika oracle tidak valid atau checkpoint tidak lengkap, tolak tanpa mutation.
3. Simpan checkpoint privat; artefak publik hanya berisi referensinya. Persist journal intent dan undo descriptor sebelum write.
4. Jalankan satu `docker compose up -d --no-deps --pull never` untuk target dengan image ID immutable. Hitung perintah backend terpisah dari tool call agen.
5. Ambil oracle `post` dengan suite yang sama. Commit hanya jika post valid, service tidak crash, `mu(post) <= mu(pre)`, dan tidak ada pemeriksaan yang semula lulus menjadi gagal. `mu` adalah jumlah pemeriksaan gagal.
6. Jika post memburuk atau tidak pasti, lakukan undo idempotent dengan budget pemulihan terpisah. Periksa konfigurasi dan oracle setelah undo. Jika verifikasi gagal, tandai `recovery_failed` dan blok tindakan berikutnya.
7. Simpan `result.json` terminal sebelum cleanup eksperimen. Jika fault berakhir selama penilaian, tandai `fault_intervened`; jangan atribusikan pemulihan kepada agen.

Hasil `committed` dapat memiliki `mitigation_success=false`. Container running atau HTTP 200 saja tidak cukup untuk menyatakan pemulihan fungsi.

## Modul dan artefak

`research/orchestrator/tnr.py` memiliki model, journal, state machine, dan startup reconciliation. `research/service/mitigation.py` adalah executor Compose. `research/observer/health.py` membentuk oracle request, semantik, runtime, serta performa. `research/agent/actions.py`, `tasks.py`, dan `live.py` menyambungkan tindakan dan evaluasi ke lifecycle. Konfigurasi disimpan terpusat di `research/utils/config.py`; katalog kandidat terpisah dari manifest fault.

Setiap transaksi menulis `request.json`, `checkpoint-manifest.json`, `journal.jsonl`, `health-pre.json`, `health-post.json`, `health-after-undo.json` bila diperlukan, dan `result.json` di `research/experiments/runs/<experiment_id>/tnr/<transaction_id>/`. Severity tidak diketahui ditulis `null`. Checkpoint privat berada di `research/agent/local/tnr-private/`, diabaikan Git dan tidak dikirim ke model.

Ground truth hanya untuk evaluator. Tidak ada injector plan, credential, atau checkpoint privat di prompt. Artefak eksperimen lama append-only.

## Review repository dan keputusan desain

Pada HEAD acuan, `actions.py` menghentikan injector dan memanggil `restore_service()` dari baseline; `tasks.py` menilai mitigation lewat status running dan riwayat tindakan; `live.py` memegang `fault_lock()` dan melakukan cleanup; `compose.py` memiliki snapshot tersensor yang tidak cukup sebagai sumber undo. Probe dalam `semantic_probe.py` berguna sebagai fondasi oracle, sedangkan `semantic.py` memvalidasi keberadaan fault, bukan pemulihan. Implementasi ini memisahkan jalur-jalur tersebut.

Controller menerima konteks kepemilikan lock dari live lifecycle. Semua mutation agen dan undo berlangsung dalam lock itu; controller tidak mengambil lock non-reentrant kedua. Cleanup terjadi sesudah hasil terminal, kecuali pada `recovery_failed`. Satu transaksi berisi satu perubahan. Default mutation nonaktif. Katalog kandidat hanya memuat alias `baseline` bagi dua service yang sudah memiliki skenario faulty image. Katalog tidak dipilih berdasarkan scenario ID dan tidak membocorkan ground truth.

Checkpoint privat mencatat image ID, environment aktual, CPU, memory, mount, network, container ID, status lifecycle, serta image kandidat immutable. Container ID hanya untuk audit dan boleh berubah setelah recreate. Sumber rollback adalah data privat tersebut, bukan `get_resolved_compose_config()` yang tersensor. Executor menolak writable mount, environment yang tidak dapat direkonstruksi, drift limit atau mount/network, image lokal yang tidak tersedia, dan service di luar katalog.

Journal memakai urutan `write_intent` → write → `write_completed` → commit atau undo. Catatan dipersist dengan `fsync`. Saat startup, transaksi nonterminal direkonsiliasi ke checkpoint; commit yang sudah ada di journal difinalisasi tanpa undo. Timeout perintah Docker diperlakukan sebagai hasil tidak pasti dan memblokir tindakan baru. Hal ini tidak membuktikan kesetaraan seluruh state aplikasi.

Oracle memakai suite pemeriksaan yang sama pada pre dan post, traffic rendah, serta sampel minimum. Harga EUR memakai fixture produk publik; checkout memakai sesi/cart uji terpisah. Data kosong, error request, dan sampel tidak cukup membuat laporan tidak valid. Oracle pre tidak valid menolak sebelum mutation; oracle post tidak valid memicu undo; oracle setelah undo tidak valid menghasilkan `recovery_failed`. Skor agregat tidak boleh menutupi kegagalan baru. Budget tindakan tidak menghapus kewajiban undo.

Evaluasi memisahkan `agent_submitted`, `transaction_status`, `undo_verified`, `mitigation_success`, dan `fault_intervened`. Keberhasilan dinilai dari laporan transaksi yang tercatat sebelum cleanup, bukan state baseline setelah cleanup. Pengujian skenario live harus memastikan injector plan tetap di sisi evaluator.

## Pengujian dan kriteria selesai

Jalankan:

```bash
python -m unittest research.tests.test_tnr
python -m unittest research.tests.test_aiops_agent research.tests.test_image_live research.tests.test_remediation
```

Kasus wajib: commit berhasil; commit tanpa kemajuan; regresi dan kegagalan baru; hasil bisnis salah meskipun container running; checkpoint dan oracle pre tidak valid; oracle post timeout; write dengan respons hilang; undo gagal; startup reconciliation; dua mutation bersamaan; aksi di luar allowlist; fault berakhir; recommendation-only tetap tanpa mutation; tidak ada credential atau ground truth bocor.

Tes fake tidak membuktikan semantik Docker. Uji integrasi harus membuktikan restore image, environment trigger, limit, mount, network, dan fungsi pada satu skenario faulty image. Uji tidak boleh mengubah data eksperimen lama. Jika Compose diubah, jalankan `docker compose config` dan pemeriksaan runtime sesuai `AGENTS.md`.

Metrik evaluasi: keberhasilan fungsi, commit/abort/recovery failed, intervensi, rasio undo terverifikasi, regresi, inconclusive, durasi investigasi/tindakan/verifikasi/undo, tool call, perintah backend, token, dan biaya. Perbandingan dengan dan tanpa controller memerlukan action space, oracle, budget, kondisi awal, serta pengulangan yang setara.

## Catatan implementasi dan validasi

- Unit test controller dan regresi agen berjalan dengan `.venv/bin/python`.
- Uji Compose dengan faulty image `currencyservice` membuktikan undo kembali ke image checkpoint. Uji `checkoutservice` membuktikan undo juga mengembalikan environment trigger.
- Satu run skenario `FI-CODE-RETURN-01` pada stack lengkap menghasilkan transaksi `committed`, severity 1 menjadi 0, dan `mitigation_success=true`; artefak ada di run baru `EXP-20261114T141027915349Z-25e71b`. Run percobaan sebelumnya tetap disimpan sebagai bukti cold-start dan keputusan commit tanpa kemajuan yang kemudian diperbaiki.
- Seluruh 21 container sehat sebelum stack uji diturunkan. Volume dipertahankan. Ambang latency 5 detik dipilih sebelum run validasi setelah pengukuran cold-start 3,16 detik.
- Oracle saat ini memakai request langsung dan ambang latency/error yang tetap, belum metrik Prometheus terpisah. Crash recovery, konkurensi lintas proses, dan semantik checkout dalam skenario live memerlukan uji lanjutan. Jangan mengklaim faithful undo atas state yang tidak masuk checkpoint.
