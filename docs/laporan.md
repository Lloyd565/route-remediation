# Closed-Loop Route Remediation dengan Agen LLM Cloud di Mininet

**Mata kuliah:** Otomasi Jaringan & SDN, Tugas T06 (Part B: Cloud AI agents in Mininet)
**Penulis:** _[nama / NIM]_
**Tanggal:** 10 Desember 2026
**Kode & data:** repositori `route-remediation`, commit `5ae8f48` (kode yang menghasilkan data kampanye)

---

## Abstrak

Kami membangun loop otomasi tertutup yang memantau jaringan Mininet berisi enam router FRRouting. Loop mendeteksi pelanggaran *intent* jalur keluar (egress), lalu meminta usulan perbaikan berupa perubahan BGP *local-preference* kepada model bahasa di cloud (Groq, `openai/gpt-oss-20b`) melalui *tool calling*. Setiap usulan baru diterapkan setelah lolos *rule-checker* lokal. Penerapan dilakukan secara atomik lewat `vtysh`, lalu diverifikasi, dan dibatalkan (*rollback*) bila verifikasi gagal.

Kami membandingkan lima pendekatan:
- failover protokol statis (BGP + BFD),
- skrip ambang batas non-AI,
- agen Groq dengan pola *zero-shot*,
- agen Groq dengan pola *ReAct*,
- model bahasa kecil lokal (`qwen2.5:3b` via Ollama) dalam dua pola yang sama.

Perbandingan dilakukan pada tiga jenis gangguan: degradasi bertahap, kesalahan konfigurasi metrik, dan *link flap*. Masing-masing diulang 5 kali, sehingga totalnya 90 run.

Hasil utama:
- Agen Groq *zero-shot* memulihkan semua gangguan bertahap dan kesalahan konfigurasi (100%). Median MTTR-nya 9,8 s dan 8,8 s, hanya sekitar 1 s lebih lambat dari skrip ambang batas (8,7 s dan 7,4 s). Selisih itu adalah waktu inferensi.
- Failover statis tidak mampu menangani kedua jenis gangguan tersebut (20% dan 0%).
- Model lokal tidak pernah berhasil memulihkan gangguan, tetapi juga tidak pernah merusak jaringan karena *rule-checker* memblokir usulan berbahaya.
- Pada *link flap*, semua metode pulih dalam sekitar 0,1 s karena yang bekerja adalah failover protokol.

---

## 1. Pendahuluan

### 1.1 Masalah

Model bahasa lokal di laptop bersaing memperebutkan CPU dengan emulator jaringan yang sedang diukur. Model di cloud jauh lebih cepat, tetapi menimbulkan dua risiko:
1. Agen tanpa pengendali bisa melampaui batas laju API. Batas *free tier* Groq adalah 30 request per menit dan 8K token per menit.
2. Agen bisa langsung menerapkan rute yang belum diverifikasi, termasuk saat API bermasalah.

### 1.2 Tujuan

1. Membangun loop remediasi tertutup dengan pengaman lokal: pembatas laju, *rule-checker*, eksekusi atomik, verifikasi, dan *rollback*.
2. Mengukur:
   - waktu pemulihan (MTTR),
   - tingkat keberhasilan remediasi,
   - *overhead* inferensi,
   - token per insiden,
   - biaya API,
   - beban CPU host.
3. Membandingkan agen cloud dengan failover statis, skrip non-AI, dan model lokal.

---

## 2. Desain Sistem

### 2.1 Topologi (data plane)

Topologi terdiri dari enam router FRR 8.1 di Mininet 2.3.0. Satu instance FRR berjalan per router dalam *network namespace* masing-masing.

| AS | Router | Peran |
|---|---|---|
| 65001 | R3 | Core, terhubung ke host sumber h1 |
| 65001 | R1 | Edge A → R4 (ISP-A), **jalur primer**, local-pref 200 |
| 65001 | R2 | Edge B → R5 (ISP-B), **jalur cadangan**, local-pref 100 |
| 65002 | R4 | ISP-A |
| 65003 | R5 | ISP-B |
| 65004 | R6 | Tujuan, terhubung ke host h2 (10.0.2.0/24) |

- Di dalam AS65001 berjalan OSPF dan iBGP *full mesh*. Antar-AS memakai eBGP dengan timer 3/9 s.
- *Intent* yang dijaga: trafik h1 → h2 keluar lewat R1. Trafik boleh lewat R2 hanya selama jalur primer terdegradasi.
- Ruang lingkup remediasi hanya egress, karena local-preference hanya memengaruhi pemilihan titik keluar AS.

### 2.2 Gateway (komponen baru)

Gateway adalah proses Python di host, terletak di antara agen dan router.

- **Pembatas laju dua dimensi.** Pembatas menghitung request per menit dan token per menit, dengan margin aman 25 RPM dan 7K TPM di bawah batas Groq.
  - Saat menerima HTTP 429, klien menghormati `retry-after` (dibatasi maksimal 60 s). Jika header itu tidak ada, klien memakai *exponential backoff* dengan *jitter*.
  - Kuota harian ("per day") langsung dilaporkan tanpa retry, karena kuota itu tidak akan pulih dalam satu run.
- **Rule-checker lokal.** Usulan hanya diterima bila memenuhi semua syarat berikut:
  - router adalah r1 atau r2;
  - prefiks adalah 10.0.2.0/24;
  - nilai local-pref bertipe `int` 0..1000 (string `"250"`, float, dan boolean ditolak, bukan dikonversi);
  - link yang *akan* membawa egress setelah perubahan dalam kondisi sehat;
  - tidak sedang dalam masa *cooldown*.

  Link pemenang diprediksi dari local-pref **aktual** kedua edge, bukan dari nilai baseline.
- **Eksekusi atomik.** Satu proses `vtysh` menyisipkan entri `route-map ... permit 5` ke route-map inbound milik neighbor, lalu menjalankan `clear bgp ... soft in`. Snapshot konfigurasi diambil sebelum perubahan.
- **Verifikasi dan rollback.** Setelah perubahan, best path di R3 diperiksa. Jika egress tidak berpindah sesuai prediksi, snapshot dipulihkan.

### 2.3 Agen

Agen memiliki tiga *tool* dengan skema JSON:
- `query_bgp_routes(router_id)`
- `get_link_packet_loss(interface_id)`
- `apply_local_preference(router_id, prefix, preference_val)`

Keluaran *tool* diringkas sebelum dikirim ke model. Gateway mem-*parse* JSON dari `vtysh` dan hanya mengirim field yang relevan, untuk menghemat token.

Agen berjalan dalam dua pola:
- ***Zero-shot*:** satu request. Konteks best path R3 disertakan di prompt, dan model wajib memanggil `apply_local_preference`.
- ***ReAct*:** maksimal 5 langkah. Model bebas memanggil *tool* query terlebih dahulu sebelum bertindak.

*Prompt* sistem berisi fakta topologi dan aturan *rule-checker*, tetapi **tidak** berisi nilai local-pref yang "benar" (250/100). Model harus menalar nilainya sendiri.

### 2.4 Loop pemantauan

- Loop berjalan setiap 2 s. Telemetri diambil dengan *active probing* (`fping` per link) dan dari statistik `tc -s qdisc`.
- Link dianggap terdegradasi pada loss ≥ 10% dan sehat kembali pada loss ≤ 2%.
- Kesalahan konfigurasi dianggap terjadi bila egress berada di R2 padahal link primer sehat selama 3 siklus berturut-turut.
- Skrip ambang batas memakai *rule-checker*, eksekutor, dan *rollback* yang **sama** dengan agen. Perbedaannya hanya pada pembuat usulan.

---

## 3. Metodologi Eksperimen

### 3.1 Lingkungan

| Komponen | Nilai |
|---|---|
| Host | Ubuntu 22.04.5 *bare metal*, kernel 6.8, 16 vCPU, 15 GiB RAM |
| Perangkat lunak | Mininet 2.3.0, FRR 8.1, Python 3.10, iperf3, tc-netem, fping |
| LLM cloud | Groq `openai/gpt-oss-20b`, `reasoning_effort=medium`, *free tier* |
| LLM lokal | Ollama 0.40.21, `qwen2.5:3b`, CPU saja |
| sysctl | `net.core.netdev_max_backlog=5000` |

### 3.2 Gangguan (fault)

| Gangguan | Jadwal | Pelanggaran *intent* |
|---|---|---|
| Bertahap | netem pada egress r1-r4: delay 50 ms + loss 5 → 10 → 20 → 40% (tiap 10 s), dibersihkan pada +90 s | Saat loss mencapai 10% |
| Kesalahan metrik | local-pref baseline ISP-B diubah menjadi 300, sehingga egress pindah ke R2 padahal R1 sehat; dibersihkan pada +60 s | Saat kesalahan disuntikkan |
| *Link flap* | r1-r4 *down* 3 s / *up* 10 s, diulang 3 kali | Saat link pertama kali *down* |

Selama setiap run, `iperf3` TCP berjalan terus-menerus dari h1 ke h2.

### 3.3 Metode yang dibandingkan

1. **Static:** failover protokol saja (BGP + BFD dengan timer bawaan FRR). BFD hanya diaktifkan pada run ini.
2. **Threshold:** skrip ambang batas non-AI.
3. **Groq zero-shot**
4. **Groq ReAct**
5. **SLM zero-shot** (qwen2.5:3b lokal)
6. **SLM ReAct**

### 3.4 Prosedur

- Topologi dibangun ulang untuk setiap kombinasi metode × gangguan.
- Sebelum setiap run, jaringan dikembalikan ke baseline. Prosesnya:
  - menghapus netem, flap, kesalahan metrik, BFD, dan entri remediasi seq 5 di kedua edge;
  - memeriksa bahwa seq 5 benar-benar hilang;
  - menunggu jalur primer kembali.
- Setiap run terdiri dari 10 s *warm-up*, lalu jadwal gangguan. Pengamatan berlangsung 150 s (bertahap), 90 s (metrik), dan 80 s (flap) sejak gangguan dimulai.
- Data yang dicatat per run:
  - jalur R3 setiap 0,1 s;
  - CPU host setiap 1 s;
  - throughput iperf3 per detik;
  - setiap event loop (deteksi, usulan, diterapkan, ditolak, rollback);
  - setiap panggilan LLM (latensi, token, status).
- Seluruh kampanye (90 run) berlangsung 3,3 jam.

### 3.5 Definisi metrik

- **Atribusi.** BGP dan BFD dapat memindahkan trafik sendiri. Perpindahan jalur hanya dikreditkan ke loop bila perubahan loop diterapkan saat trafik **belum** berada di jalur tujuan. Selain itu, perpindahan dikreditkan ke protokol.
- **Tercapai:** jalur bertahan minimal 5 s.
- **MTTR:**
  - Gangguan bertahap dan flap: waktu dari pelanggaran *intent* sampai *failover* ke R2 terverifikasi.
  - Kesalahan metrik: waktu sampai egress kembali ke R1.

  Untuk loop, waktu yang dipakai adalah waktu verifikasi perubahan. Untuk protokol, waktu yang dipakai adalah saat jalur mulai stabil.
- **Sukses:**
  - Bertahap: *failover* dilakukan oleh pihak yang diharapkan (loop; untuk static, protokol), dan egress berakhir di R1.
  - Metrik: egress dikembalikan ke R1 oleh pihak yang diharapkan.
  - Flap: egress berakhir di R1, dan loop tidak pernah mengarahkan trafik ke link yang sedang mati.
- **Overhead inferensi:** total waktu menunggu model per insiden (jumlah latensi semua panggilan LLM dalam satu run).
- **Rasio throughput:** rata-rata throughput selama gangguan dibagi rata-rata 8 s sebelum gangguan.

---

## 4. Hasil

![MTTR per metode](img/mttr.png)

*Gambar 1. MTTR setiap run yang sukses (titik) dan mediannya (garis). Angka di bawah nama metode menunjukkan jumlah run yang sukses dari 5 run. Metode yang tidak punya run sukses tidak memiliki MTTR.*

### 4.1 Keberhasilan dan MTTR

| Metode | Bertahap: sukses | MTTR rerata / median (s) | Metrik: sukses | MTTR rerata / median (s) | Flap: sukses | MTTR median (s) |
|---|---|---|---|---|---|---|
| Static | 1/5 (20%) | 74,3 / 74,3 | 0/5 (0%) | – | 5/5 | 0,10 |
| Threshold | **5/5 (100%)** | 9,1 / 8,7 | **5/5 (100%)** | 7,4 / 7,4 | 5/5 | 0,10 |
| Groq zero-shot | **5/5 (100%)** | 11,0 / 9,8 | **5/5 (100%)** | 8,7 / 8,8 | 5/5 | 0,12 |
| Groq ReAct | 4/5 (80%) | 16,4 / 18,0 | 5/5 (100%) | 15,1 / 10,3 | 5/5 | 0,08 |
| SLM zero-shot | 0/5 (0%) | – | 0/5 (0%) | – | 5/5 | 0,10 |
| SLM ReAct | 0/5 (0%) | – | 0/5 (0%) | – | 5/5 | 0,12 |

### 4.2 Biaya inferensi (median per insiden)

| Metode | Gangguan | Request | Token | Latensi per request (s) | Overhead inferensi (ms) |
|---|---|---|---|---|---|
| Groq zero-shot | Bertahap / Metrik | 2 / 1 | 1.955 / 926 | 1,11 / 1,34 | 2.507 / 1.335 |
| Groq ReAct | Bertahap / Metrik | 3 / 2 | 3.029 / 2.060 | 1,03 / 1,10 | 3.497 / 1.927 |
| SLM zero-shot | Bertahap / Metrik | 2 / 4 | 1.254 / 2.510 | 3,03 / 3,85 | 8.969 / 14.359 |
| SLM ReAct | Bertahap / Metrik | 5 / 5 | 5.766 / 4.778 | 6,20 / 5,80 | 41.361 / 28.824 |

- **Total pemakaian Groq** selama kampanye (30 run Groq): 101.383 token. Angka ini masih di bawah batas 200K token per hari.
  - Tidak ada satu pun HTTP 429, sehingga pembatas laju lokal mencegah semua pelanggaran batas.
  - Ada 3 respons HTTP 400 dari 224 panggilan: model tidak memanggil *tool* padahal `tool_choice=required`. Kejadian ini dicatat sebagai `llm_error`.
- **Biaya API: $0** (*free tier*).
- ***Smoke test*:** satu *intent* uji menghasilkan *tool call* terstruktur dalam **1.035 ms** (826 token). Angka ini di atas target slide (< 800 ms). Pilot sehari sebelumnya mencatat 798 ms, jadi latensi Groq bervariasi dari hari ke hari.

### 4.3 Dampak ke jaringan dan host (median)

| Metode | Rasio throughput (bertahap) | CPU host bertahap / metrik / flap (%) | Di jalur cadangan saat primer sehat, flap (s) |
|---|---|---|---|
| Static | 0,54 | 12,7 / 19,0 / 19,0 | 3,6 |
| Threshold | 0,89 | 17,8 / 19,3 / 19,4 | **17,7** |
| Groq zero-shot | 0,89 | 17,7 / 19,3 / 19,2 | 3,7 |
| Groq ReAct | 0,83 | 17,0 / 19,2 / 19,2 | 3,6 |
| SLM zero-shot | 0,40 | 13,5 / 25,9 / 24,5 | 3,6 |
| SLM ReAct | 0,39 | 22,1 / 31,4 / **40,1** | 3,6 |

---

## 5. Pembahasan

**1. Gangguan bertahap dan kesalahan konfigurasi tidak bisa diselesaikan oleh protokol.**
- BFD dan BGP hanya bereaksi saat sesi putus.
- Pada degradasi bertahap, loss 40% membuat sesi BFD naik-turun. Jalur berpindah 18 kali (median), dan hanya 1 dari 5 run yang akhirnya stabil di jalur cadangan (setelah 74 s). Throughput turun ke 0,54.
- Kesalahan local-pref sama sekali tidak terlihat oleh protokol, karena dari sudut pandang BGP konfigurasi itu sah.

Inilah ruang yang diisi loop tertutup: dengan remediasi, throughput tetap sekitar 0,89.

**2. Agen cloud *zero-shot* hampir setara skrip non-AI.**
- Groq *zero-shot* sukses 100% pada kedua gangguan.
- Selisih MTTR-nya dengan *threshold* sekitar 1 s (bertahap 9,8 vs 8,7 s; metrik 8,8 vs 7,4 s). Selisih itu sesuai dengan overhead inferensi 1,3–2,5 s per insiden.
- Variasi MTTR pada gangguan bertahap (IQR sekitar 5–7 s, sama untuk semua metode loop) terutama berasal dari waktu deteksi probe di bawah loss acak, bukan dari model.

**3. ReAct lebih mahal dan tidak lebih baik.**
- ReAct memakai 1,5–3 kali lebih banyak request dan token, dan MTTR-nya lebih lambat.
- Satu run bertahap gagal. Saat *revert*, model mengusulkan local-pref R1 = 200, padahal R2 masih bernilai 300 dari *failover* sebelumnya.
  - Perubahan itu tidak memindahkan jalur. Prediksi *rule-checker* (berbasis local-pref aktual) mengenalinya, dan loop tetap berstatus terdegradasi lalu mencoba lagi.
  - Model baru memilih nilai yang benar (R1 = 300) setelah 69 s, melewati akhir jendela pengamatan.
- Dua run metrik ReAct (21,0 dan 23,7 s) melambat karena pola serupa. Episode pertama menaikkan R1 ke 200, yang tidak berpengaruh karena R2 bernilai 300 akibat kesalahan. Baru episode kedua (3–4 request) menurunkan R2 ke 0 atau 50, dan itu memulihkan jalur.

Untuk tugas berlingkup sempit dengan satu "kenop", tambahan langkah penalaran ReAct lebih banyak menambah biaya daripada ketepatan.

**4. Model lokal kecil aman tetapi tidak efektif.**
- `qwen2.5:3b` tidak pernah memulihkan gangguan.
- Usulan tipikalnya adalah R1 = 200, yaitu nilai baseline yang tidak mengubah apa pun.
  - Pada gangguan bertahap, usulan ini ditolak *rule-checker* dengan alasan `target link unhealthy: r1-r4`.
  - Pada kesalahan metrik, usulan ini lolos (aman, terverifikasi tidak memindahkan jalur), tetapi tidak memperbaiki apa pun.
- Tidak ada satu pun usulan SLM yang memperburuk jaringan. *Rule-checker* menjadi pengaman yang membuat model lemah sekalipun aman dipakai.
- Biayanya nyata:
  - latensi 3–7 s per request (CPU-only);
  - overhead hingga 41 s per insiden;
  - CPU host naik hingga 40% (flap, ReAct), dibanding sekitar 19% untuk Groq.

Data ini mendukung premis tugas: memindahkan inferensi ke cloud membebaskan CPU yang dibutuhkan emulator.

**5. *Link flap* adalah wilayah protokol.**
- Semua metode pulih dalam sekitar 0,1 s melalui *fast-external-failover* BGP. Loop tidak perlu bertindak.
- Perbedaan muncul setelah link naik kembali:
  - Skrip *threshold* bereaksi pada probe yang diambil saat link mati, lalu menahan trafik di jalur cadangan selama 17,7 s (median) padahal primer sudah sehat.
  - Metode lain hanya sekitar 3,6 s, yaitu waktu konvergensi BGP biasa.
- Agen LLM, yang lebih lambat memutuskan, justru tidak sempat "terlambat bereaksi".

**6. Pengaman lokal bekerja sesuai rancangan.**
- Tidak ada rollback yang diperlukan pada 90 run, karena setiap usulan yang diterapkan memindahkan jalur sesuai prediksi.
- Tidak ada HTTP 429.
- Penolakan *rule-checker* dalam kampanye:
  - 16 usulan SLM yang akan menahan trafik di link r1-r4 yang terdegradasi (`target link unhealthy`), dan 5 usulan SLM karena *cooldown*;
  - 14 usulan *threshold* saat flap karena *cooldown*;
  - 1 usulan *threshold* yang akan mengarahkan trafik ke link yang sedang mati.

  Semuanya ditolak sebelum menyentuh router.

---

## 6. Keterbatasan dan Penyimpangan dari Rencana

| Rencana (slide) | Realisasi | Alasan |
|---|---|---|
| Llama-3.1-8B di Groq | `openai/gpt-oss-20b` | Llama-3.1-8B dihentikan Groq per 2026-08-16. Klien bersifat *model-agnostic*. |
| Deteksi lewat *interface errors* | *Active probing* (`fping`) + `tc -s qdisc` | Loss dari netem tidak muncul di penghitung error antarmuka (`ip -s link`), dan ini sudah diverifikasi. |
| 10 run per kombinasi | 5 run per kombinasi | Keterbatasan waktu. Runner bisa dilanjutkan ke 10 run dengan perintah yang sama. |
| Smoke test < 800 ms | 1.035 ms (pilot: 798 ms) | Latensi *free tier* Groq bervariasi. |
| `net.ipv4.ip_forward=1` | Host = 0 | Nilai ini per *network namespace*. Router Mininet melakukan *forwarding* di namespace masing-masing, jadi nilai di host tidak berpengaruh. |
| Python asyncio | Thread + loop sinkron | Hanya satu loop per run. Pembatas laju bersifat *thread-safe*. |

Keterbatasan lain:
- n = 5 per kombinasi, sehingga sebaran (IQR) hanya indikatif dan tidak ada uji signifikansi.
- Atribusi loop vs protokol bergantung pada sampling jalur 0,1 s.
- CPU diukur untuk seluruh host, bukan per proses.
- Hanya satu prefiks dan satu "kenop" (local-pref egress), sehingga generalisasi ke kebijakan BGP yang lebih kompleks belum diuji.

---

## 7. Kesimpulan

Loop remediasi tertutup dengan agen LLM cloud dapat memulihkan gangguan yang tidak tertangani protokol (degradasi bertahap dan kesalahan konfigurasi) dengan tingkat keberhasilan 100% dan MTTR sekitar 9–10 s. Angka ini hanya sekitar 1 s di atas skrip ambang batas, dan biayanya $0 di *free tier*.

Pola *zero-shot* lebih baik daripada ReAct untuk tugas berlingkup sempit ini: lebih cepat, lebih murah, dan lebih andal. Model lokal kecil tidak cukup cakap, tetapi pengaman lokal (*rule-checker*, verifikasi, *rollback*) menjamin bahwa model yang salah pun tidak merusak jaringan.

Untuk *link flap*, failover protokol tetap yang paling tepat. Peran loop adalah melengkapi protokol, bukan menggantikannya.

---

## Lampiran: Reproduksi

```bash
# setup (lihat README.md): venv, .env berisi GROQ_API_KEY, ollama serve
sudo -n .venv/bin/python -m pytest tests -v -s -p no:cacheprovider    # 156 tes
sudo -n .venv/bin/python experiments/run.py --runs 5                  # kampanye (~3,3 jam)
.venv/bin/python experiments/analyze.py experiments/out/campaign.jsonl --out experiments/report
```

Data mentah ada di `experiments/out/campaign.jsonl` (satu baris JSON per run, ditambah satu baris metadata), dan transkrip percakapan agen ada di `experiments/out/transcripts.jsonl`.
