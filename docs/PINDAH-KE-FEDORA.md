# Pindah ke Fedora: memindahkan pengembangan blueVM dari Windows

Dokumen ini untuk pemilik PC blueVM dan ditulis untuk orang awam. Isinya cara memindahkan pengembangan blueVM dari Windows (dengan WSL) ke Fedora di PC yang sama: apa yang diselesaikan dulu di Windows, alat yang dipasang di Fedora, cara mengambil folder blueVM, dan apa yang dikerjakan Claude sesudahnya.

| | |
|---|---|
| Untuk | Pemilik PC blueVM, setelah Fedora terpasang lewat [panduan dual boot](PANDUAN-DUALBOOT.md) |
| PC | ASRock B550 Pro4, Ryzen 5 5500GT (grafis bawaannya menampilkan desktop Fedora), RTX 3070 Ti (nanti diserahkan ke VM Windows 11), RAM 2×16 GB |
| Sistem | Fedora 45 Workstation di samping Windows (dual boot) |
| Disusun | 21 Desember 2026, dari dokumentasi resmi dan isi repo, lalu direvisi di hari yang sama setelah dua review independen dan satu putaran verifikasi ulang. Sumbernya ada di bagian [Sumber](#7-sumber) |
| Status | Bagian 3 dipakai di PC ini pada 22 Desember 2026 dengan Cara 1; folder repo-nya bukan `~/blueVM`, dan urutannya sedikit berbeda. Baseline tes sudah tercatat di [PROGRESS](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora) |

> **Sebelum mulai**
>
> - Baca dokumen ini sekali sampai habis. [Bagian 4](#4-catatan-untuk-sesi-claude-berikutnya) ditujukan untuk Claude; kamu tidak perlu menjalankan apa pun dari sana.
> - [Bagian 2](#2-sebelum-meninggalkan-windows) dikerjakan selagi kamu masih di Windows. [Bagian 3](#3-di-fedora-menyiapkan-tempat-kerja-bluevm) dikerjakan setelah [panduan dual boot](PANDUAN-DUALBOOT.md) selesai sampai [Tahap 9](PANDUAN-DUALBOOT.md#tahap-9-setelah-fedora-terpasang): pengaturan awal, update pertama, dan jam. Langkah pertama di bagian **Langkah blueVM berikutnya** pada Tahap 9 adalah dokumen ini.
> - **Simpan dokumen ini dan laporan akhir Claude di HP sebelum meninggalkan Windows**, apa pun hasil push-nya. Caranya ada di [2.2](#22-yang-kamu-kerjakan) langkah 6.
> - **Salin perintah, jangan diketik ulang.** Perintah di bagian 3 panjang dan mudah salah ketik. Buka dokumen ini di Firefox di Fedora, salin perintahnya, lalu tempel di Terminal (caranya di [langkah 3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal)):
>   - Kalau Claude sudah push (bagian 2), buka https://github.com/multi-moon-project/bluevm/blob/bluevm/docs/PINDAH-KE-FEDORA.md. Setiap kotak perintah di sana punya tombol salin di pojok kanan atasnya. Kalau repo-mu privat, masuk dulu ke GitHub di Firefox.
>   - Kalau belum ada push, buka e-mail berisi dokumen ini di Firefox. Kalau lampirannya hanya terunduh, buka file itu dari folder **Downloads** dengan aplikasi **Text Editor**. Salin hanya baris perintahnya. Jangan ikut menyalin baris berisi tiga tanda petik terbalik (```` ``` ````), yang menandai awal dan akhir kotak perintah.
> - **Cara bertanya ke Claude.** Sampai Claude Code siap di Fedora ([langkah 3.8](#38-buka-bluevm-di-vs-code-dan-jalankan-claude-code)), pakai aplikasi Claude di HP, atau buka claude.ai di Firefox. Lampirkan file ini, lalu tulis nomor langkahnya, apa yang sudah kamu lakukan, dan apa yang terlihat di layar (foto, atau salin tulisannya). Jangan pernah menulis password apa pun di chat.
> - Kalau ragu atau layar tidak sesuai dokumen ini, berhenti dan tanyakan dulu. Jangan menebak.

## Daftar isi

1. [Ringkasan](#1-ringkasan)
2. [Sebelum meninggalkan Windows](#2-sebelum-meninggalkan-windows)
3. [Di Fedora: menyiapkan tempat kerja blueVM](#3-di-fedora-menyiapkan-tempat-kerja-bluevm)
4. [Catatan untuk sesi Claude berikutnya](#4-catatan-untuk-sesi-claude-berikutnya)
5. [Urutan pekerjaan di Fedora](#5-urutan-pekerjaan-di-fedora)
6. [Ada masalah?](#6-ada-masalah)
7. [Sumber](#7-sumber)

## 1. Ringkasan

### Kenapa pindah sekarang

Pada 21 Desember 2026 kamu memutuskan: pengembangan blueVM pindah ke Fedora segera setelah gelombang kerja yang sedang berjalan lolos verifikasi penuh (lihat [rencana kerja di PROGRESS](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora)). Alasannya:

- Sisa pekerjaan helper host `bluevm-host` memakai alat asli Fedora, misalnya grubby, dracut, hook libvirt, dan SELinux. Di WSL alat itu hanya bisa ditiru, dan hasilnya tetap harus dicocokkan lagi dengan alat aslinya.
- Di Fedora tes berjalan langsung, tanpa WSL.
- Jendela wizard blueVM bisa dicoba di layar sungguhan.
- Uji GPU passthrough pertama bisa dimulai lebih cepat. Hanya Linux yang terpasang langsung di PC yang bisa menyerahkan RTX 3070 Ti ke VM.

### Yang sudah selesai di Windows

Fase 1, Fase 2 (kecuali verifikasi akhirnya di hardware baru), sebagian Fase 3 (perencana RAM/CPU, pembuat XML profil VM dengan GPU `managed='no'`, inti provisioning wizard, dan infrastruktur tes GTK), serta awal Fase 4 (`bluevm-host check`, wrapper root, kebijakan polkit, dan tmpfiles). Gelombang terakhir lolos verifikasi penuh pada 21 Desember 2026. Semuanya baru diuji dengan test driver libvirt dan data sintetis, belum di hardware asli. Status rincinya ada di PROGRESS: [batch Fase 1–3](PROGRESS.md#pekerjaan-yang-sedang-berjalan-batch-fase-13), [Fase 3](PROGRESS.md#fase-3-wizard-vm-passthrough), dan [Fase 4](PROGRESS.md#fase-4-helper-host-bluevm-host-dan-hook-libvirt).

### Yang berlanjut di Fedora

Mencatat hasil tes pertama di Fedora, mengambil data uji dari hardware asli, menyelesaikan sisa wizard (bagian W2, W4–W6) dan sisa `bluevm-host` (bagian S2–S12), lalu checklist uji hardware dan uji passthrough pertama. Urutannya ada di [bagian 5](#5-urutan-pekerjaan-di-fedora). Arti W dan S ada di tabel [Istilah](#istilah).

### Yang tidak berubah

- **Windows tetap ada.** Perpindahan ini sendiri tidak mengubah apa pun di Windows. Dari Fedora, partisi Windows paling jauh hanya dibaca, tidak pernah ditulis ([Cara 3](#cara-3-dari-partisi-windows-read-only)). Perubahan Windows yang memang ada di panduan dual boot, misalnya Jalur B, tetap mengikuti panduan itu.
- **WSL Ubuntu.** Di Jalur A, WSL Ubuntu dan paket tesnya tetap ada; mau dihapus atau tidak, itu keputusanmu nanti (lihat [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik)). Di Jalur B, WSL ikut terhapus bersama Windows 10. Itu tidak masalah, karena tes kini berjalan di Fedora.
- **Dokumen ini hanya menyiapkan tempat kerja.** Tidak ada langkah yang menyentuh driver GPU atau menu boot. Satu hal yang perlu kamu tahu: kalau layanan virtualisasi Fedora (libvirt) belum terpasang, [langkah 3.7](#37-pasang-paket-pengembangan-butuh-sudo) ikut memasang dan menyalakannya, termasuk jaringan virtual bawaan untuk VM. Keadaan sebelum pemasangan dicatat dulu di [langkah 3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal).

### Peta langkah

| Bagian | Isi | Dikerjakan oleh | Kira-kira |
|---|---|---|---|
| [2.1](#21-yang-dikerjakan-claude) | Verifikasi akhir, commit, dan push | Claude, dengan nama dan email git darimu. Saat push pertama kamu masuk ke GitHub di jendela yang muncul | Sampai gelombang ini selesai |
| [2.2](#22-yang-kamu-kerjakan) | Memperbarui salinan folder blueVM di hard disk backup, lalu menyimpan dokumen ini dan laporan akhir Claude di HP | Kamu | 15–20 menit |
| [2.3](#23-titik-beku-folder-bluevm-di-windows-tidak-diubah-lagi) | Titik beku: setelah laporan akhir Claude, folder blueVM di Windows tidak diubah lagi | Claude dan kamu | — |
| [Panduan dual boot](PANDUAN-DUALBOOT.md) | Ganti hardware dan pasang Fedora | Kamu | Lihat panduannya |
| [3.1–3.5](#31-terminal-salin-tempel-sudo-dan-catatan-awal) | Terminal, catatan keadaan awal, git, GitHub, VS Code, Claude Code | Kamu | 30 menit |
| [3.6](#36-ambil-folder-bluevm) | Mengambil folder blueVM | Kamu | 10–20 menit |
| [3.7](#37-pasang-paket-pengembangan-butuh-sudo) | Paket pengembangan | Kamu | 10–20 menit |
| [3.8–3.9](#38-buka-bluevm-di-vs-code-dan-jalankan-claude-code) | Membuka blueVM di VS Code dan mengirim pesan pertama | Kamu, lalu Claude | 10 menit |
| [5](#5-urutan-pekerjaan-di-fedora) | Tes pertama di Fedora dan pekerjaan berikutnya | Claude, dengan izinmu untuk setiap perubahan sistem. Perintah `sudo` kamu jalankan sendiri | Berhari-hari, bertahap |

### Istilah

| Istilah | Artinya |
|---|---|
| **Repo** | Folder proyek blueVM beserta seluruh riwayat perubahannya, yang tersimpan di folder tersembunyi `.git` |
| **Commit** | "Simpan" untuk seluruh isi repo pada satu titik, lengkap dengan nama dan email pembuatnya |
| **Branch** | Jalur riwayat di dalam repo. Pekerjaan blueVM disimpan di branch `bluevm` |
| **Push** dan **clone** | Push mengirim commit ke GitHub. Clone kebalikannya: mengunduh repo dari GitHub |
| **Terminal** | Jendela untuk mengetik perintah di Fedora |
| **sudo** | Awalan perintah yang menjalankannya sebagai administrator. Fedora meminta password-mu dulu, di Terminal |
| **Authentication Required** | Jendela Fedora yang meminta password-mu untuk satu tindakan administrator, misalnya membuka partisi atau tersambung ke sistem virtualisasi |
| **Read-only** | Hanya dibaca. Tidak ada yang ditulis atau diubah |
| **Home** | Folder pribadimu di Fedora, `/home/<nama penggunamu>`. Di perintah ditulis `~` |
| **Lint** | Pemeriksaan otomatis gaya penulisan dan kesalahan umum di kode |
| **Baseline** | Hasil tes pertama di Fedora yang dicatat sebagai patokan. Hasil berikutnya dibandingkan dengannya |
| **W… dan S…** | Nomor bagian pekerjaan. W untuk wizard (jendela pembuat VM), S untuk `bluevm-host` (helper host) |
| **vfio-pci** | Driver Linux yang memegang RTX 3070 Ti supaya kartu itu bisa diserahkan ke VM |
| **initramfs** | Berkas kecil yang dimuat pertama kali saat Fedora menyala, sebelum sistem utamanya |
| **Hook libvirt** | Program kecil yang dijalankan libvirt secara otomatis saat VM menyala atau mati |
| **IOMMU group** | Kelompok perangkat yang hanya bisa diserahkan ke VM bersama-sama |
| **Looking Glass** | Program untuk menampilkan layar VM Windows di desktop Fedora |

## 2. Sebelum meninggalkan Windows

Bagian ini dikerjakan selagi kamu masih memakai Windows, sebelum mengganti hardware dan memasang Fedora.

### 2.1 Yang dikerjakan Claude

1. Menyelesaikan gelombang yang sedang berjalan: W0, perbaikan W1 dan W3, dan S1 (lihat [rencana kerja](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora)).
2. Menjalankan sendiri verifikasi penuh: semua tes, pemeriksaan kode (lint), dan pemeriksaan paket.
3. Memperbarui PROGRESS dan ARSITEKTUR. Sebelum commit dan laporan akhir, Claude juga menulis catatan titik beku bertanggal di bagian atas PROGRESS dan di [rencana kerja](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora): setelah laporan akhir, folder blueVM di Windows tidak diubah lagi, dan pekerjaan berlanjut di Fedora ([2.3](#23-titik-beku-folder-bluevm-di-windows-tidak-diubah-lagi)). Catatan itu ikut ter-commit (kalau ada commit) dan ikut tersalin ke backup, sehingga sesi Claude baru di Windows juga membacanya.
4. Kalau kamu sudah memberi nama dan email untuk git ([2.4](#24-nama-dan-email-untuk-git)), dan semua tes lolos: membuat commit di branch `bluevm`, memeriksa bahwa tidak ada data pribadi yang ikut, lalu push ke repo GitHub-mu, https://github.com/multi-moon-project/bluevm. Push pertama butuh kamu di depan PC (lihat kotak di bawah).
5. Kalau commit sudah dibuat tapi push gagal: menyimpan seluruh riwayatnya dalam satu file bernama `bluevm.bundle`, di `C:\Users\<nama akunmu>\Documents\bluevm.bundle`. File itu sengaja diletakkan di samping folder blueVM, bukan di dalamnya, supaya ikut tersalin bersama folder Documents dan tidak tercampur dengan isi repo.
6. Memberi **laporan akhir**: hasil verifikasi, push berhasil atau tidak (dengan nomor commit terakhir yang ada di GitHub), cara mana yang kamu pakai di [langkah 3.6](#36-ambil-folder-bluevm), dan salinan mana yang paling baru (GitHub, folder `blueVM-terbaru` di hard disk backup, atau keduanya). Setelah laporan ini berlaku [titik beku](#23-titik-beku-folder-bluevm-di-windows-tidak-diubah-lagi).

Dengan push, folder blueVM di Fedora cukup diunduh dari GitHub. Tanpa push, folder itu disalin manual, lalu Claude merapikan salinannya.

> **Push pertama: kamu masuk ke GitHub**
>
> PC ini belum pernah mengirim kode ke GitHub, jadi saat push pertama Windows membuka jendela masuk GitHub (dari Git Credential Manager, bagian dari Git). Jendela ini memang diharapkan. Claude memberi tahu sebelum push, dan hanya melakukan push saat kamu ada di depan PC.
>
> 1. Di jendela itu, pilih **Sign in with your browser**.
> 2. Di browser, masuk ke akun GitHub yang memiliki repo `multi-moon-project/bluevm`.
> 3. Kalau halaman izin menampilkan bagian **Organization access** dengan `multi-moon-project`, klik **Grant** di sampingnya (atau **Request**, kalau hanya tombol itu yang ada).
> 4. Klik tombol hijau **Authorize** (tulisan lengkapnya bisa sedikit berbeda).
> 5. Kembali ke Claude dan kabari bahwa kamu sudah login.
>
> Kalau tidak muncul jendela apa pun, berarti Windows sudah menyimpan login GitHub-mu. Itu tidak masalah.

> **E-mail dari GitHub setelah push**
>
> Setelah push, GitHub menjalankan pemeriksaan otomatis dan bisa mengirim e-mail bahwa pemeriksaan gagal, misalnya **Run failed: Check code using pre-commit**. Itu sudah diperkirakan: satu file yang sedang menunggu keputusanmu (`virtinst/bluevm/artifacts.py`) belum lolos pemeriksaan gaya kode. Itu bukan masalah di PC-mu, dan pilihannya ada di [bagian 5](#5-urutan-pekerjaan-di-fedora). Claude memeriksa hasil pemeriksaan itu.

### 2.2 Yang kamu kerjakan

1. **Beri Claude nama dan email untuk git.** Cara memilihnya ada di [2.4](#24-nama-dan-email-untuk-git). Tanpa nama dan email, commit dan push tidak bisa dibuat, dan folder blueVM harus disalin manual di Fedora.
2. **Hadir saat Claude melakukan push**, untuk masuk ke GitHub di jendela yang muncul (kotak di [2.1](#21-yang-dikerjakan-claude)).
3. **Tunggu laporan akhir Claude** bahwa gelombang ini lolos verifikasi penuh. Kalau hari ganti hardware tiba sebelum laporan itu, minta Claude berhenti di titik yang aman, menulis catatan titik beku seperti di 2.1 langkah 3, dan memberi tahu kapan folder blueVM boleh disalin, lalu tetap kerjakan langkah 4. Pekerjaan yang belum lolos verifikasi tetap pekerjaan terbaru, jadi harus ikut di backup.
4. **Pastikan hard disk backup berisi folder blueVM yang terbaru.**
   - Kalau backup di [Tahap 1.1 panduan dual boot](PANDUAN-DUALBOOT.md#11-backup-data-penting) belum kamu buat, kerjakan Tahap 1.1 sekarang, setelah laporan Claude. Folder blueVM dan `bluevm.bundle` (kalau ada) otomatis ikut, karena keduanya ada di Documents. Lalu lanjut ke langkah 5.
   - Kalau backup itu sudah dibuat sebelum laporan Claude, isinya mungkin sudah lama. Perbarui begini:
     1. Colok hard disk backup.
     2. Di hard disk itu, buat folder baru bernama `blueVM-terbaru`. Kalau folder `blueVM-terbaru` sudah ada dari pembaruan sebelumnya, jangan menyalin ke dalamnya. Klik kanan folder lama itu, pilih **Rename**, ganti namanya menjadi `blueVM-lama`, lalu buat folder `blueVM-terbaru` yang baru. Kalau `blueVM-lama` juga sudah ada, berhenti dan tanyakan Claude.
     3. Buka `C:\Users\<nama akunmu>\Documents`, lalu salin folder **blueVM** utuh ke dalam `blueVM-terbaru`. Salin foldernya sekaligus, jangan isinya satu per satu, supaya folder tersembunyi `.git` di dalamnya ikut tersalin. Kalau ada file `bluevm.bundle` di samping folder blueVM, salin juga ke `blueVM-terbaru`. Kalau muncul jendela **Replace or Skip Files**, jangan pilih apa pun di dalamnya: tutup jendela itu dengan tombol **X** di pojok kanan atas, lalu tanyakan Claude.
     4. Klik kanan folder blueVM yang asli, pilih **Properties**, dan catat **Size** dan **Contains**. Lakukan hal yang sama pada salinannya. Angkanya harus sama. Kalau berbeda, jangan lanjut dulu; tanyakan Claude.
   - Kalau backup-mu di cloud, bukan di hard disk: dokumen ini menganggap backup ada di hard disk. Jangan unggah folder blueVM lewat sinkronisasi folder, karena folder `.git` berisi ribuan file kecil yang bisa rusak atau tertinggal. Pastikan push berhasil, atau minta Claude menyiapkan satu file yang aman untuk diunggah, lalu tanyakan Claude cara mengambilnya di Fedora.

   Langkah ini **wajib** kalau push belum berhasil. Di Jalur B, langkah ini harus selesai sebelum [6B.2](PANDUAN-DUALBOOT.md#6b2-matikan-mode-raid) langkah 3, karena sesudahnya Windows 10 tidak bisa menyala lagi dan 6B.4 menghapus seluruh isi SSD. Kalau push sudah berhasil, langkah ini tetap dianjurkan sebagai cadangan.
5. **Hapus file login Claude dari backup, lalu lepas hard disk-nya.** Backup Tahap 1.1 ikut menyalin folder `.claude`, termasuk file `.credentials.json` yang berisi login Claude-mu.
   - Di hard disk backup (colok lagi kalau sudah dicabut), bukan di PC: buka salinan folder `.claude`, klik file `.credentials.json` sekali, tekan **Shift+Delete** (hapus permanen, tanpa Recycle Bin), lalu klik **Yes**. Kalau file itu tidak terlihat, tanyakan Claude.
   - Kalau folder `.claude` juga kamu simpan di cloud: hapus `.credentials.json` dari salinan folder `.claude` lewat situs cloud-nya, lalu kosongkan juga tempat sampah cloud itu (**Trash** atau **Recycle bin**).
   - Jangan hapus file yang ada di PC: Claude di Windows masih memakainya. Di Fedora kamu login baru di [langkah 3.8](#38-buka-bluevm-di-vs-code-dan-jalankan-claude-code).
   - Terakhir, lepas hard disk dengan aman: klik ikon **Safely Remove Hardware and Eject Media** di pojok kanan bawah (kadang tersembunyi di balik tanda **^**), pilih hard disk itu, lalu cabut setelah Windows mengizinkan.
6. **Simpan dokumen ini dan laporan akhir Claude di HP**, apa pun hasil push-nya. Kirim file `C:\Users\<nama akunmu>\Documents\blueVM\docs\PINDAH-KE-FEDORA.md` ke e-mail-mu sendiri. Di e-mail yang sama, tempel teks laporan akhir Claude (blok teksnya di chat, tekan **Ctrl+C**, lalu tempel), atau lampirkan foto layarnya. Lalu buka e-mail itu sekali di HP untuk memastikan lampiran dan laporannya terbaca. Isi laporan itu kamu perlukan lagi di [langkah 3.6](#36-ambil-folder-bluevm) dan [3.9](#39-pesan-pertama-untuk-claude).

Tidak ada lagi yang perlu kamu siapkan. Setelah ini, lanjutkan [panduan dual boot](PANDUAN-DUALBOOT.md) seperti biasa, dengan memperhatikan titik beku di bawah.

### 2.3 Titik beku: folder blueVM di Windows tidak diubah lagi

Supaya salinan yang kamu bawa ke Fedora benar-benar yang terbaru, ada satu titik beku: **laporan akhir Claude** ([2.1](#21-yang-dikerjakan-claude) langkah 6).

- Setelah laporan akhir, Claude tidak lagi mengubah file apa pun di folder blueVM di Windows, termasuk PROGRESS. Catatan titik beku dari [2.1](#21-yang-dikerjakan-claude) langkah 3 sudah ada di PROGRESS. Tanda "push selesai" di PROGRESS dicentang nanti oleh Claude di Fedora.
- Kalau selama panduan dual boot (Tahap 1–6) kamu masih bertanya ke Claude di Windows, mulai setiap chat baru di sana dengan kalimat ini: *Jangan ubah file apa pun di folder blueVM; aku hanya bertanya.* Atau bertanyalah lewat aplikasi Claude di HP atau claude.ai. Jawabannya cukup tinggal di chat. Hasil yang penting untuk blueVM, misalnya Jalur A atau B dari Tahap 2, kamu tulis lagi di pesan pertama untuk Claude di Fedora ([langkah 3.9](#39-pesan-pertama-untuk-claude)).
- Kalau Claude tetap perlu mengubah file sesudah laporan akhir: minta Claude menyimpan perubahannya seperti di [2.1](#21-yang-dikerjakan-claude) langkah 4–5 (commit, lalu push atau `bluevm.bundle`) dan memberi laporan akhir yang baru. Lalu kerjakan lagi [2.2](#22-yang-kamu-kerjakan) langkah 4, bagian untuk backup yang sudah dibuat: kalau folder `blueVM-terbaru` sudah ada, namanya diganti dulu menjadi `blueVM-lama`, lalu salinan baru dibuat. Lepas hard disk dengan aman seperti di akhir langkah 5, dan simpan laporan yang baru seperti di langkah 6. Lakukan paling lambat sebelum [6B.2](PANDUAN-DUALBOOT.md#6b2-matikan-mode-raid) langkah 3 di Jalur B (setelah itu Windows 10 tidak bisa menyala lagi), atau sebelum [Tahap 7](PANDUAN-DUALBOOT.md#tahap-7-coba-fedora-dari-flashdisk) di Jalur A.
- Di pesan pertama untuk Claude di Fedora, kamu menulis apakah Claude di Windows masih mengubah file setelah laporan akhir yang terakhir. Kalau ya, Claude di Fedora membandingkan salinan-salinannya dulu sebelum mulai bekerja.

### 2.4 Nama dan email untuk git

Setiap commit menyimpan nama dan email pembuatnya, juga tanggal, jam, dan zona waktu komputer saat commit dibuat. Semuanya terlihat oleh siapa pun yang bisa membuka repo itu di GitHub. Jadi:

- **Nama:** boleh nama asli atau nama panggilan. Nama ini tidak harus sama dengan nama pengguna GitHub-mu.
- **Email:** disarankan memakai **email noreply GitHub**, alamat khusus dari GitHub berbentuk `ID+USERNAME@users.noreply.github.com`. Dengan alamat ini email pribadimu tidak ikut terbit, dan commit tetap terhubung ke akun GitHub-mu walaupun nama penggunanya nanti diganti.
- **Zona waktu:** kalau zona waktumu tidak boleh terlihat, minta Claude membuat commit dengan jam UTC (jam dunia).
- **Siapa yang bisa melihat:** buka https://github.com/multi-moon-project/bluevm. Di samping nama repo tertulis **Public** atau **Private**. Kalau **Public**, semua isi repo bisa dibaca siapa pun, termasuk catatan hardware di folder `docs`. Mau dibuat privat atau tidak, itu keputusanmu; kabari Claude.

Cara mendapatkan email noreply:

1. Buka https://github.com dan masuk ke akunmu.
2. Klik foto profil di pojok kanan atas, lalu **Settings**.
3. Di kolom kiri, bagian **Access**, klik **Emails**.
4. Centang **Keep my email addresses private**. Alamat noreply-mu, yang berakhiran `@users.noreply.github.com`, muncul di halaman itu. Salin alamat itu.

   Kalau alamatnya tidak terlihat, buka `https://api.github.com/users/<nama pengguna GitHub-mu>` di browser (ganti bagian dalam kurung siku, termasuk kurungnya, dengan nama penggunamu). Angka di baris `"id"` adalah ID-mu, dan alamatnya menjadi `<ID>+<nama pengguna>@users.noreply.github.com`. Atau kirim saja nama penggunamu ke Claude, dan Claude yang menyusunnya.
5. Dianjurkan: centang juga **Block command line pushes that expose my email**. GitHub lalu menolak push yang tanpa sengaja memakai email pribadimu.

Kirim nama, alamat noreply, dan pilihan jam commit (UTC atau jam lokal) ke Claude lewat chat. Jangan menuliskannya di file mana pun di dalam repo. Di Fedora kamu menyebutkan ketiganya sekali lagi di pesan pertama untuk Claude ([langkah 3.9](#39-pesan-pertama-untuk-claude)), dan Claude memasangnya setelah kamu memastikan isinya benar.

## 3. Di Fedora: menyiapkan tempat kerja blueVM

Mulai bagian ini setelah panduan dual boot selesai sampai Tahap 9, dan PC tersambung ke internet. Kerjakan langkahnya berurutan.

> **Aturan aman di Fedora** (berlaku untuk bagian ini dan sesudahnya)
>
> - Jangan pasang driver NVIDIA di Fedora ([Tahap 9](PANDUAN-DUALBOOT.md#jangan-pasang-driver-nvidia-di-fedora)), dan jangan klik **Enable Third-Party Repositories** ([Pengaturan awal](PANDUAN-DUALBOOT.md#pengaturan-awal)).
> - Partisi Windows dan hard disk backup hanya dibuka read-only ([Cara 2](#cara-2-dari-hard-disk-backup-read-only) dan [Cara 3](#cara-3-dari-partisi-windows-read-only)). Dari sana kamu hanya menyalin (**Ctrl+C**). Jangan memindah, mengganti nama, atau menghapus apa pun di sana.
> - **Password Fedora hanya diketik di tempat-tempat ini:** di layar login Fedora (termasuk konsol teks di [bagian 5](#5-urutan-pekerjaan-di-fedora)), di Terminal saat diminta (setelah tulisan `[sudo] password for ...`, atau oleh perintah `passwd`), dan di jendela **Authentication Required**. Jangan pernah mengetiknya di chat Claude, di panel Claude di VS Code, atau di aplikasi Claude di HP. Claude tidak pernah memintanya.
> - Menjalankan tes dan `bluevm-host` adalah tugas Claude, dan tes tidak pernah memakai `sudo`. Perintah yang butuh `sudo` hanya dijalankan setelah kamu menyetujui perintah persisnya, dan kamu sendiri yang menempelnya di Terminal-mu ([bagian 5](#5-urutan-pekerjaan-di-fedora)).
> - Jangan menyalin folder `.claude` dari backup ke Fedora. Di Fedora kamu cukup login ulang.
> - Jangan pernah menjalankan `virsh nodedev-detach` ([alasannya](#libvirt-menyuruh-melepas-gpu-secara-manual)).

### 3.1 Terminal, salin-tempel, sudo, dan catatan awal

1. Tekan tombol **Windows** di keyboard, ketik `Terminal`, lalu tekan **Enter**.
2. Untuk menempel perintah yang sudah kamu salin, klik di jendela Terminal, lalu tekan **Ctrl+Shift+V** (bukan Ctrl+V). Setelah perintahnya muncul, tekan **Enter**.
3. Kalau setelah itu muncul baris baru yang diawali tanda `>` dan tidak terjadi apa-apa, perintahnya terpotong saat disalin. Tekan **Ctrl+C**, lalu salin dan tempel ulang seluruh perintah.
4. Untuk menyalin tulisan dari Terminal, misalnya untuk dikirim ke Claude, blok tulisannya dengan mouse, lalu tekan **Ctrl+Shift+C**.
5. Untuk mengubah sebagian perintah yang sudah ditempel, misalnya nama partisi, jangan tekan **Enter** dulu. Pindahkan kursor dengan tombol panah kiri dan kanan, hapus yang salah dengan **Backspace**, ketik penggantinya, lalu tekan **Enter**. Kalau perintahnya dua baris, lebih mudah menyalin, mengubah, dan menjalankan satu baris setiap kali.

Langkah bertanda **butuh sudo** memasang program untuk seluruh sistem. Karena itu Fedora meminta password-mu dulu:

- Muncul `[sudo] password for ...`: ketik password Fedora-mu, lalu tekan **Enter**. Password tidak terlihat saat diketik. Itu normal.
- Muncul pertanyaan `Is this ok [y/N]:`: ketik `y`, lalu tekan **Enter**. Kecuali kalau tepat di atasnya ada tulisan `Importing OpenPGP key`: baca baris `From`. Jawab `y` hanya kalau isinya diawali `file:///etc/pki/rpm-gpg/RPM-GPG-KEY-fedora` (kunci Fedora sendiri), atau persis `https://packages.microsoft.com/keys/microsoft.asc` (kunci VS Code, [langkah 3.4](#34-pasang-vs-code-butuh-sudo)). Selain itu, jawab `N` dan tanyakan Claude.
- Perintah selesai kalau Terminal kembali menampilkan baris perintah (diakhiri tanda `$`) tanpa tulisan `Error`.
- Kalau password ditolak, lihat [Password sudo ditolak](#password-sudo-ditolak).

#### Catat keadaan awal Fedora (tanpa sudo)

Sebelum memasang apa pun, jalankan perintah ini sekali:

```bash
test -e ~/bluevm-sebelum-pasang.txt || {
  rpm -q git-core cpio dnf5-plugins gnome-boxes virt-manager libvirt-daemon-kvm libvirt-daemon-config-network qemu-kvm edk2-ovmf swtpm swtpm-tools python3-libvirt
  systemctl is-enabled virtqemud.socket virtnetworkd.socket
  systemctl is-active virtqemud.socket
} > ~/bluevm-sebelum-pasang.txt 2>&1
```

Perintah ini hanya membaca daftar program yang sudah terpasang dan keadaan layanan virtualisasi Fedora, lalu menyimpannya ke file `bluevm-sebelum-pasang.txt` di Home. Tidak ada yang diubah, dan file yang sudah ada tidak ditimpa. Yang diharapkan: tidak muncul tulisan apa pun. Claude membaca file itu di sesi pertama, untuk mengetahui apa yang sudah ada di Fedora sebelum langkah 3.2 dan 3.7 memasang program. Kalau langkah 3.7 terlanjur dikerjakan, lewati perintah ini dan sebutkan di pesan pertama.

### 3.2 Pasang git dan GitHub CLI (butuh sudo)

**Butuh sudo**, karena perintah ini memasang program baru untuk seluruh sistem.

```bash
sudo dnf install git gh
```

Perintah ini memasang git (pencatat riwayat kode) dan GitHub CLI (`gh`, alat untuk masuk ke akun GitHub dari Terminal), keduanya dari sumber paket Fedora sendiri. Git kemungkinan besar sudah terpasang; kalau begitu, dnf hanya memberi tahu bahwa paketnya sudah ada. Paket `gh` ini dirawat oleh Fedora, bukan oleh GitHub, dan untuk keperluan ini sudah cukup.

Cek hasilnya:

```bash
git --version
gh --version
```

Dua perintah ini hanya menampilkan versi program. Yang diharapkan: baris berisi nomor versi, misalnya `git version 2.56.1`. Kalau muncul `command not found`, ulangi perintah pemasangan dan perhatikan pesan error-nya.

### 3.3 Masuk ke GitHub

1. Masuk ke GitHub:

   ```bash
   gh auth login -s workflow
   ```

   Perintah ini menghubungkan Terminal dengan akun GitHub-mu lewat browser, supaya Fedora bisa mengambil dan mengirim kode blueVM. Bagian `-s workflow` menambahkan izin untuk mengirim file pemeriksaan otomatis GitHub (folder `.github/workflows`) yang ada di repo blueVM. Tanpa izin itu, GitHub menolak push yang membawa file tersebut, misalnya push pertama dari Fedora kalau Windows belum pernah push. Jawab pertanyaannya dengan tombol panah dan **Enter**. Kata-katanya bisa sedikit berbeda:
   - Akun di mana: **GitHub.com**.
   - Protokol: **HTTPS**.
   - Apakah git memakai login GitHub-mu: **Y**.
   - Cara login: **Login with a web browser**.

   Terminal lalu menampilkan kode sekali pakai (misalnya `ABCD-1234`). Tekan **Enter**. Firefox terbuka; masukkan kode itu. Kalau halaman izin menampilkan bagian **Organization access** dengan `multi-moon-project`, klik **Grant** di sampingnya (atau **Request**, kalau hanya tombol itu yang ada). Lalu klik tombol hijau **Authorize**. Kembali ke Terminal: harus muncul tulisan bahwa kamu sudah login (`Logged in as ...`).

2. Cek login dan pastikan git memakainya:

   ```bash
   gh auth status
   gh auth setup-git
   ```

   Perintah pertama menampilkan akun GitHub yang sedang login. Di baris `Token scopes` harus ada `'workflow'`. Perintah kedua memastikan git memakai login itu saat mengambil atau mengirim kode.
   - Kalau `gh auth status` bilang kamu belum login, ulangi langkah 1.
   - Kalau `'workflow'` tidak ada di baris `Token scopes`, jalankan `gh auth refresh -h github.com -s workflow`, setujui di browser seperti di langkah 1, lalu cek lagi.

Nama dan email untuk commit tidak perlu kamu isi di sini. Kamu menyebutkannya di pesan pertama untuk Claude ([langkah 3.9](#39-pesan-pertama-untuk-claude)), dan Claude memasangnya setelah kamu memastikan isinya benar.

### 3.4 Pasang VS Code (butuh sudo)

**Butuh sudo**, karena langkah ini mendaftarkan sumber paket untuk seluruh sistem dan memasang programnya.

Pakai cara resmi Microsoft di bawah. **Jangan memasang VS Code dari aplikasi Software** (versi Flathub). Versi itu bukan buatan Microsoft dan berjalan terkurung, sehingga terminal di dalamnya tidak bisa memakai Python, libvirt, dan alat tes yang dipasang di Fedora.

1. Daftarkan sumber paket VS Code. Ini satu perintah yang terdiri dari dua baris; salin keduanya sekaligus:

   ```bash
   sudo rpm --import https://packages.microsoft.com/keys/microsoft.asc &&
   echo -e "[code]\nname=Visual Studio Code\nbaseurl=https://packages.microsoft.com/yumrepos/vscode\nenabled=1\nautorefresh=1\ntype=rpm-md\ngpgcheck=1\ngpgkey=https://packages.microsoft.com/keys/microsoft.asc" | sudo tee /etc/yum.repos.d/vscode.repo > /dev/null
   ```

   Perintah ini memasang kunci tanda tangan Microsoft dan mendaftarkan sumber paket VS Code, supaya VS Code ikut ter-update bersama update Fedora. Kalau berhasil, tidak muncul tulisan apa pun. Sumber paket ini hanya untuk VS Code. Ini bukan **Third-Party Repositories** dari Tahap 9: pengaturan itu tetap mati.

2. Pasang VS Code:

   ```bash
   sudo dnf install --refresh code
   ```

   Perintah ini mengunduh dan memasang VS Code dari sumber paket tadi. Kalau dnf menanyakan kunci (`Importing OpenPGP key`), ikuti petunjuk di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal).

3. Cek hasilnya:

   ```bash
   code --version
   ```

   Perintah ini hanya menampilkan versi VS Code. Yang diharapkan: beberapa baris, yang pertama berupa nomor versi. VS Code juga muncul di daftar aplikasi sebagai **Visual Studio Code**.

### 3.5 Pasang Claude Code (tanpa sudo)

```bash
curl -fsSL https://claude.ai/install.sh | bash
```

Perintah ini mengunduh pemasang resmi Claude Code dan memasangnya di folder pribadimu (`~/.local/bin`), jadi tidak perlu sudo. Claude Code memperbarui dirinya sendiri di latar.

1. Tutup Terminal, lalu buka Terminal baru.
2. Cek hasilnya:

   ```bash
   claude --version
   ```

   Perintah ini hanya menampilkan versi Claude Code. Yang diharapkan: satu baris berisi nomor versi. Kalau muncul `command not found`, lihat [bagian ini](#claude-code-tidak-ditemukan-atau-tidak-bisa-login).

Catatan:

- Login ke Claude dilakukan nanti di [langkah 3.8](#38-buka-bluevm-di-vs-code-dan-jalankan-claude-code).
- Aplikasi desktop Claude untuk Linux belum mendukung Fedora. Di Fedora, Claude dipakai lewat Terminal dan VS Code.
- Fedora tidak tercantum di daftar sistem resmi Claude Code, tapi dokumentasinya menyediakan cara pasang untuk Fedora. Cara di atas belum pernah dicoba di Fedora 45.

### 3.6 Ambil folder blueVM

Pilih satu cara. Cara 1–3 di sini adalah cara mengambil folder blueVM; jangan tertukar dengan Jalur A dan B di panduan dual boot.

- **[Cara 1](#cara-1-dari-github): dari GitHub.** Pakai ini kalau laporan akhir Claude menyebut push berhasil dan GitHub sebagai salinan terbaru. Ini cara paling bersih.
- **[Cara 2](#cara-2-dari-hard-disk-backup-read-only): dari hard disk backup, read-only.** Pakai ini kalau belum ada push, atau kalau laporan Claude menyebut `blueVM-terbaru` lebih baru daripada GitHub.
- **[Cara 3](#cara-3-dari-partisi-windows-read-only): dari partisi Windows, read-only.** Hanya kalau hard disk backup tidak bisa dipakai, dan hanya dengan syarat di bagian itu.

Kalau ragu apakah push sudah ada, buka https://github.com/multi-moon-project/bluevm/tree/bluevm di Firefox (kalau repo-mu privat, masuk dulu ke GitHub). Kalau halaman itu menampilkan daftar file, termasuk folder `docs` dan file `bluevm-host`, dan laporan Claude tidak menyebut salinan lain yang lebih baru, pakai Cara 1.

#### Cara 1: dari GitHub

```bash
git clone -b bluevm https://github.com/multi-moon-project/bluevm.git ~/blueVM
```

Perintah ini mengunduh repo blueVM (branch `bluevm`) ke folder `blueVM` di Home. Ukurannya sekitar 100 MB.

Yang diharapkan: baris `Cloning into '/home/.../blueVM'...`, beberapa baris kemajuan, lalu kembali ke baris perintah tanpa tulisan `fatal`.

Cek hasilnya:

```bash
cd ~/blueVM
git status
```

Perintah pertama masuk ke folder blueVM, perintah kedua menampilkan keadaan repo. Yang diharapkan: `On branch bluevm` dan `nothing to commit, working tree clean`.

Kalau Terminal meminta `Username for 'https://github.com'`, atau muncul tulisan `fatal`, lihat [Cara 1 gagal](#cara-1-gagal).

#### Cara 2: dari hard disk backup (read-only)

Folder blueVM disalin dari hard disk backup ke Home. Hard disk itu dibuka **read-only**, supaya tidak ada yang ditulis ke hard disk backup selama kamu menyalin. Setelah itu Claude merapikan salinannya di sesi pertama.

1. Colok hard disk backup. Fedora biasanya langsung membukanya, dan namanya muncul di kolom kiri aplikasi **Files**. Jangan buka atau salin apa pun dari sana dulu.
2. Cari nama partisi hard disk itu:

   ```bash
   lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINTS
   ```

   Perintah ini hanya menampilkan daftar disk dan partisi. Hard disk USB biasanya bernama `sda` atau `sdb`, dan partisinya `sda1`, `sda2`, dan seterusnya. Cari partisi yang ukurannya hampir sebesar hard disk backup-mu, dengan FSTYPE `ntfs` atau `exfat`. Jangan pilih partisi yang namanya diawali `nvme`: itu SSD di dalam PC. Perintah di langkah berikutnya memakai `sda1`; kalau namanya lain, ganti bagian itu di setiap perintah (caranya di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal) langkah 5). Kalau ragu, foto hasilnya dan tanyakan Claude.
3. Tutup hard disk itu, lalu buka lagi dalam mode baca saja:

   ```bash
   udisksctl unmount -b /dev/sda1
   udisksctl mount -b /dev/sda1 -o ro
   ```

   Perintah pertama menutup hard disk yang tadi dibuka Fedora secara otomatis. Kalau muncul tulisan `not mounted`, itu wajar. Perintah kedua membukanya lagi read-only (`ro` artinya read-only). Yang diharapkan di akhir: `Mounted /dev/sda1 at /run/media/...`. Untuk hard disk USB, Fedora biasanya tidak meminta password. Kalau muncul `target is busy`, tutup semua jendela Files, lalu tempel lagi kedua perintah.
4. Pastikan hard disk itu benar-benar read-only:

   ```bash
   findmnt -no FSTYPE,OPTIONS,TARGET -S /dev/sda1
   ```

   Perintah ini menampilkan cara hard disk itu dibuka. Bagian keduanya harus diawali `ro,`. Kalau diawali `rw,`, jangan menyalin apa pun: jalankan `udisksctl unmount -b /dev/sda1`, lalu tanyakan Claude.
5. Buka **Files**, lalu hard disk backup di kolom kiri, lalu folder `blueVM-terbaru` dari [2.2](#22-yang-kamu-kerjakan). Jangan pakai folder `blueVM-lama`: itu salinan lama yang sudah diganti. Kalau folder `blueVM-terbaru` tidak ada, buka folder `Documents` dari backup Tahap 1.1. Salinan di sana mungkin lebih lama, jadi sebutkan di pesan pertama untuk Claude ([langkah 3.9](#39-pesan-pertama-untuk-claude)).
6. Klik folder **blueVM** sekali, lalu tekan **Ctrl+C**. Klik **Home** di kolom kiri, lalu tekan **Ctrl+V**. Tunggu sampai penyalinan selesai. Kalau muncul pertanyaan **Merge** atau **Replace**, klik **Cancel** dan tanyakan Claude: artinya folder `blueVM` sudah ada di Home.
7. Kalau ada file `bluevm.bundle` di samping folder blueVM tadi, salin juga ke **Home** dengan cara yang sama.
8. Klik ikon eject (⏏) di samping nama hard disk di kolom kiri. Setelah namanya hilang dari kolom kiri, cabut hard disk-nya.

Kalau salah satu langkah tidak berjalan seperti ini, atau muncul error saat menyalin, lihat [Ada masalah?](#6-ada-masalah).

#### Cara 3: dari partisi Windows (read-only)

Hanya bisa kalau folder blueVM ada di Windows yang sekarang terpasang. Partisi Windows dibuka **read-only**, jadi tidak ada yang ditulis ke Windows.

- **Jalur A** panduan dual boot: Windows 10 tetap, jadi folder blueVM masih di tempatnya.
- **Jalur B**: isi Windows 11 berasal dari hard disk backup. Pakai cara ini hanya kalau hard disk backup tidak terbaca di Fedora, dan yang kamu pulihkan ke Windows 11 di [6B.6](PANDUAN-DUALBOOT.md#6b6-setelah-windows-11-menyala) adalah folder `blueVM-terbaru`. Kalau ragu, tanyakan Claude.

> **Jangan klik partisi Windows di kolom kiri Files sampai langkah 4 menunjukkan `ro,`.** Di Fedora 45, partisi Windows langsung tampil di kolom kiri Files, biasanya dengan nama seperti `350 GB Volume`. Kalau diklik, Fedora membukanya dalam mode tulis (read-write). Dalam mode itu Linux bisa menulis catatan kecil ke partisi Windows walaupun kamu hanya menyalin. Kalau terlanjur diklik dan muncul jendela **Authentication Required**, klik **Cancel**.

1. Pastikan kamu masuk ke Fedora setelah Windows dimatikan lewat **Shut down** atau **Restart**. Hibernasi sudah dimatikan di [Tahap 6A](PANDUAN-DUALBOOT.md#matikan-hibernasi) atau [6B.6](PANDUAN-DUALBOOT.md#6b6-setelah-windows-11-menyala) panduan dual boot.
2. Cari nama partisi Windows:

   ```bash
   lsblk -o NAME,SIZE,FSTYPE,LABEL,MOUNTPOINTS
   ```

   Perintah ini hanya menampilkan daftar disk dan partisi. Cari partisi `ntfs` terbesar di SSD (namanya diawali `nvme`): biasanya sekitar `325G`, bisa sampai sekitar `376G` kalau partisi Windows dikecilkan kurang dari 150 GB. Namanya sering `nvme0n1p3`, tapi bisa berbeda; yang menentukan adalah FSTYPE dan SIZE-nya. Abaikan partisi `ntfs` yang kecil (di bawah 1G); itu partisi Recovery Windows.
   - Kalau FSTYPE partisi besar itu `BitLocker`, enkripsi perangkat Windows 11 menyala. Jangan dibuka. Pakai Cara 1 atau Cara 2.
   - Kalau kolom MOUNTPOINTS partisi itu sudah berisi alamat (misalnya diawali `/run/media/`), partisi itu sudah terbuka. Tutup dulu dengan perintah di langkah 6, lalu lanjut ke langkah 3.
3. Buka partisi itu read-only. Kalau namanya bukan `nvme0n1p3`, ganti bagian itu di perintah ini dan di perintah berikutnya (caranya di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal) langkah 5):

   ```bash
   udisksctl mount -b /dev/nvme0n1p3 -o ro
   ```

   Perintah ini membuka partisi Windows dalam mode baca saja (`ro` artinya read-only). Tidak perlu sudo, tapi Fedora meminta password-mu di jendela **Authentication Required**. Yang diharapkan: `Mounted /dev/nvme0n1p3 at /run/media/...`.
4. Pastikan partisi itu benar-benar read-only:

   ```bash
   findmnt -no FSTYPE,OPTIONS,TARGET -S /dev/nvme0n1p3
   ```

   Perintah ini menampilkan cara partisi itu dibuka. Bagian keduanya harus diawali `ro,`. Kalau diawali `rw,`, langsung jalankan perintah di langkah 6, lalu tanyakan Claude.
5. Buka **Files**. Partisi Windows kini tampil terbuka di kolom kiri. Buka `Users`, lalu folder akun Windows-mu, lalu `Documents`.
   - Kalau folder blueVM tidak ada di sana tapi ada di folder `OneDrive` (misalnya `OneDrive/Documents`), jangan salin dari sana: file OneDrive bisa hanya tersimpan di internet dan tidak terbaca dari Fedora. Tutup partisi (langkah 6) dan pakai Cara 2.
   - Klik folder **blueVM** sekali, tekan **Ctrl+C**, klik **Home** di kolom kiri, lalu tekan **Ctrl+V**. Tunggu sampai penyalinan selesai. Kalau muncul pertanyaan **Merge** atau **Replace**, klik **Cancel** dan tanyakan Claude.
   - Kalau ada file `bluevm.bundle` di `Documents`, salin juga ke **Home** dengan cara yang sama.
6. Tutup partisi Windows:

   ```bash
   udisksctl unmount -b /dev/nvme0n1p3
   ```

   Perintah ini menutup partisi Windows. Yang diharapkan: `Unmounted /dev/nvme0n1p3.` Kalau muncul `target is busy`, tutup dulu jendela Files dan Terminal yang masih membuka partisi itu, lalu ulangi.

### 3.7 Pasang paket pengembangan (butuh sudo)

**Butuh sudo**, karena perintah ini memasang program untuk seluruh sistem.

```bash
sudo dnf install virt-manager python3-pytest python3-pytest-cov meson ninja-build gettext python3-docutils pylint codespell libappstream-glib cpio acl osinfo-db python3-dogtail python3-pyatspi python3-pycodestyle xorg-x11-server-Xvfb
```

Perintah ini memasang virt-manager versi Fedora, yang sekaligus membawa semua library yang dibutuhkan blueVM, ditambah alat untuk menjalankan tes dan memeriksa kode, serta layar tiruan (Xvfb) yang membuat Claude bisa mencoba jendela blueVM tanpa mengambil alih layarmu. Kalau layanan virtualisasi Fedora (libvirt) belum terpasang, perintah ini ikut memasang dan menyalakannya, termasuk jaringan virtual bawaan untuk VM; keadaan sebelumnya sudah dicatat di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal). Pemasangannya bisa beberapa menit.

Yang diharapkan: dnf menampilkan daftar paket, kamu jawab `y`, lalu Terminal kembali ke baris perintah tanpa tulisan `Error`. Kalau dnf menanyakan kunci (`Importing OpenPGP key`), ikuti petunjuk di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal). Kalau muncul `No match for argument`, lihat [dnf gagal](#dnf-gagal).

> **Jangan buka Virtual Machine Manager dari daftar aplikasi.** Perintah tadi juga menambahkan aplikasi **Virtual Machine Manager**. Itu virt-manager biasa dari Fedora, tanpa menu blueVM, dan langsung tersambung ke sistem virtualisasi Fedora yang asli. virt-manager juga hanya mau berjalan satu salinan dalam satu waktu: selama aplikasi itu terbuka, blueVM dari folder `~/blueVM` tidak bisa tampil. blueVM dibuka oleh Claude dari folder `~/blueVM`, dan kamu yang mengklik menunya ([bagian 5](#5-urutan-pekerjaan-di-fedora)).

### 3.8 Buka blueVM di VS Code dan jalankan Claude Code

1. Login ke Claude Code lewat Terminal. Ini cukup sekali:

   ```bash
   cd ~/blueVM
   claude
   ```

   Perintah pertama masuk ke folder blueVM, perintah kedua menjalankan Claude Code di sana. Pada pemakaian pertama, Claude Code menanyakan beberapa pengaturan (misalnya tema warna; pilih sesukamu). Kalau ditanya cara login, pilih login dengan akun Claude berlangganan (**Claude account with subscription**, untuk Pro atau Max) kalau itu yang kamu pakai di Windows; kalau ragu, tanyakan Claude di HP sebelum memilih. Claude Code lalu membuka Firefox untuk login. Masuk dengan **akun Claude yang sama seperti di Windows**. Setelah berhasil, Terminal menampilkan `Login successful`; tekan **Enter**.
   - Kalau Firefox tidak terbuka, tekan `c` untuk menyalin alamat login, lalu tempel di Firefox.
   - Kalau browser menampilkan kode, tempel kode itu di Terminal, di tulisan `Paste code here if prompted`.
   - Kalau Claude Code menanyakan apakah kamu memercayai folder ini, pilih jawaban yang mengizinkan. Folder blueVM adalah proyekmu sendiri.

   Setelah itu ketik `/exit` lalu tekan **Enter** untuk menutupnya. Login-nya tersimpan dan ikut dipakai oleh VS Code.
2. Buka folder blueVM di VS Code:

   ```bash
   code ~/blueVM
   ```

   Perintah ini membuka VS Code dengan folder blueVM. Kalau VS Code bertanya **Do you trust the authors of the files in this folder?**, pilih **Yes, I trust the authors**.
3. Pasang ekstensi Claude Code untuk VS Code:

   ```bash
   code --install-extension anthropic.claude-code
   ```

   Perintah ini memasang ekstensi resmi Claude Code ke VS Code. Cara lain: di VS Code tekan **Ctrl+Shift+X**, cari `Claude Code`, lalu klik **Install** pada ekstensi buatan Anthropic.
4. Di VS Code, buka file apa saja dari kolom kiri, misalnya `README.md`. Klik ikon Claude (bintang oranye) di kanan atas area editor. Panel Claude terbuka. Kalau panel itu meminta login, pilih **Claude.ai subscription** dan masuk dengan akun yang sama.

   Cara lain: buka terminal di dalam VS Code lewat menu **Terminal > New Terminal**, lalu ketik `claude` dan tekan **Enter**.

### 3.9 Pesan pertama untuk Claude

Salin pesan ini ke panel Claude, ubah bagian di dalam tanda kurung siku, lalu kirim. Untuk pilihan seperti `[A / B]`, sisakan yang benar saja, misalnya `Jalur dual boot: B`.

```text
Halo Claude. Ini sesi pertama blueVM di Fedora 45, di PC yang sama. Pengembangan pindah dari Windows/WSL ke sini.

1. Baca dulu docs/PINDAH-KE-FEDORA.md, terutama bagian 4 "Catatan untuk sesi Claude berikutnya" dan bagian 5, lalu docs/PROGRESS.md.
2. Jalur dual boot: [A / B]. Hasil lain dari panduan dual boot yang perlu kamu tahu, misalnya hasil Cek kesiapan blueVM di Tahap 7 (Secure Boot, IOMMU group, memori iGPU), ditulis singkat: [tulis, atau "tidak ada"].
3. Laporan akhir Claude di Windows: [lolos verifikasi penuh / belum lolos, Claude berhenti di titik yang aman]. Commit terakhir di GitHub menurut laporan: [nomor commit / tidak ada push]. Salinan terbaru menurut laporan: [GitHub / blueVM-terbaru / keduanya]. Setelah laporan itu, Claude di Windows [tidak / masih] mengubah file blueVM.
4. Folder ini kuambil lewat [Cara 1 dari GitHub / Cara 2 dari hard disk backup / Cara 3 dari partisi Windows]. Salinannya dari: [GitHub / blueVM-terbaru / backup Tahap 1.1 / partisi Windows]. File bluevm.bundle di Home: [ada / tidak ada].
5. Catatan keadaan awal Fedora dari langkah 3.1: [ada di ~/bluevm-sebelum-pasang.txt / tidak ada].
6. Nama dan email untuk commit git: [nama] dan [alamat noreply]. Jam commit: [UTC / jam lokal]. [Atau tulis: belum kuputuskan.] Tanyakan ulang kepadaku sebelum memasangnya.
7. Mulailah dengan menyiapkan lingkungan tes dan mencatat baseline tes Fedora. Jalankan tes tanpa sudo.
8. Laporkan hasilnya dalam bahasa Indonesia yang sederhana sebelum mengerjakan hal lain.

Membuat venv lint di ~/.local/share/bluevm-lint lewat pip, tanpa sudo, boleh. Selain itu, jangan memasang paket, mengubah pengaturan Fedora, me-restart PC, atau menyentuh GPU, menu boot, dan initramfs tanpa izinku untuk setiap langkahnya. Jangan pernah meminta password-ku: perintah yang butuh sudo kujalankan sendiri di Terminal setelah kamu menunjukkan perintah persisnya.
```

### Checklist bagian 3

- [ ] File `bluevm-sebelum-pasang.txt` sudah dibuat di Home sebelum langkah 3.7, atau sengaja dilewati seperti tertulis di 3.1 (3.1)
- [ ] `git --version` dan `gh --version` menampilkan versi (3.2)
- [ ] `gh auth status` menyebut akun GitHub-mu, dan baris `Token scopes` memuat `'workflow'` (3.3)
- [ ] `code --version` menampilkan versi (3.4)
- [ ] `claude --version` menampilkan versi (3.5)
- [ ] Folder `blueVM` ada di Home; hard disk backup atau partisi Windows sudah ditutup lagi (3.6)
- [ ] Paket pengembangan terpasang tanpa `Error` (3.7)
- [ ] Claude Code sudah login, dan folder blueVM terbuka di VS Code (3.8)
- [ ] Pesan pertama sudah dikirim ke Claude, dengan nama, email, dan jam commit git, atau "belum kuputuskan" (3.9)

## 4. Catatan untuk sesi Claude berikutnya

> Bagian ini untuk Claude dan sengaja ditulis dalam bahasa Inggris supaya tepat. Kamu tidak perlu menjalankan apa pun di sini.

### 4.1 Context

- This is the first blueVM development session on the owner's Fedora 45 Workstation, which dual-boots with Windows on the reference hardware ([PROGRESS](PROGRESS.md#hardware-acuan), [ARSITEKTUR](ARSITEKTUR.md#hardware-acuan)). Until now development ran on Windows 10 with WSL2 Ubuntu 26.04: Python 3.14, libvirt 12.0.0, pytest run as root through a WSL wrapper against the Windows checkout or a copy of it under `/tmp`. None of that wrapper exists here. Run everything natively from `~/blueVM`, as the owner's normal user.
- The Windows auto-memory does not follow the repo. Claude Code keys project data by the working-directory path: `c--Users-<Windows account>-Documents-blueVM` on Windows, probably `-home-<user>-blueVM` here (inferred; check `ls ~/.claude/projects` after the first run). This section carries the standing rules from that memory. If the owner wants the old notes anyway, copy only `memory/*.md` from the backup drive, mounted read-only with the owner's go-ahead (rule 8), into the new project folder; never `.credentials.json` (step 2.2 deletes it from the backup), the history or `.claude.json`. The old note about the WSL test environment is obsolete.
- `CLAUDE.md` still says to start every session from the "Jadwal aktif T0–T5" queue. That track is declined; see the status note at the top of [that PROGRESS section](PROGRESS.md#jadwal-aktif-t0t5). Do not start it. The work order is [section 5](#5-urutan-pekerjaan-di-fedora) and the Fedora list in PROGRESS ["Rencana kerja sampai pindah ke Fedora"](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora). `CLAUDE.md` is the owner's file: section 5 asks the owner whether its start instruction should be aligned with the declined status in PROGRESS. Record that item under [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik), and do not edit `CLAUDE.md` before the owner decides.
- The owner's first message (step 3.9) gives: the dual-boot route (Jalur A or B) and any results from the dual-boot guide, such as a short summary of the Tahap 7 readiness checks; whether the last Windows report said the wave passed verification or Claude stopped at a safe point, and the last commit on GitHub and the newest copy as that report named them; whether Claude on Windows changed files after that report (section 2.3); how the checkout arrived (Cara 1 is a clone of branch `bluevm`; Cara 2 and 3 are raw copies of the Windows folder, from the backup drive or the Windows partition) and which copy it came from (GitHub, `blueVM-terbaru`, the older Tahap 1.1 backup, or the Windows partition); whether `~/bluevm.bundle` exists; whether `~/bluevm-sebelum-pasang.txt` exists; and the git identity and whether commits use UTC, or that this is undecided. Section 4.3 covers each.
- If the wave did not pass verification on Windows, run the coordinator's full verification here first (section 4.5); nothing is committed before it passes.

### 4.2 Standing rules

1. **Language.** Talk to the owner in plain Indonesian; they are a layperson. Explain each command in one sentence, and announce beforehand every window that will ask for their password. Owner-facing docs are Indonesian; design specs may stay English.
2. **PROGRESS.** Update `docs/PROGRESS.md` right after each finished task, not at the end of the session. Tick `[x]` only for verified items. Partial work stays `[~]` with file paths, commands, results and the next slice.
3. **Three status words.** Keep "diimplementasikan" (implemented), "lulus tes sintetis" (passes synthetic tests) and "terverifikasi di hardware nyata" (verified on real hardware) apart. A valid XML, a define on the test driver, a GUI smoke run or a screenshot never makes a hardware item verified.
4. **Scope.** blueVM is a legitimate Windows 11 VFIO passthrough VM manager built on virt-manager. The anti-detection track (T0–T5) is declined. Never add or suggest anything that hides virtualization from guest software: KVM hidden state, a Hyper-V vendor_id, SMBIOS overrides, CPUID or timer changes, or artifact scrubbing. `virtinst/bluevm/artifacts.py` stays as it is (the owner's interim decision under [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik)): do not import, run, extend, test, reformat or delete it, and keep it out of the explicit lint lists of section 4.5.
5. **Tests never touch the real host.** Tests use libvirt test-driver URIs only (`test://...`, `__virtinst_test__test://...`). `HostFS("/")` refuses while the suite runs (`VIRTINST_TEST_SUITE` or `PYTEST_CURRENT_TEST`), and the Phase 4 isolation fixture lets no host tool start ([FASE4 section 12.1](rancangan/FASE4-BLUEVM-HOST.md#121-isolation-rules)). Never run tests with `sudo`. A test that passes only as root is a finding to fix.
6. **Ask the owner every time** before any of the following. Show the exact command, its effect and how to undo it, and wait for a yes:
   - anything that runs as root: `sudo`, `pkexec`, `su`;
   - installing or removing system packages (`dnf`); the lint venv of section 4.4 under `~/.local/share` is not a package install and needs no approval;
   - `systemctl` changes, `sshd` included;
   - group membership (the `libvirt` group is root-equivalent; the default is not to join it, O-7);
   - any write outside `$HOME`, the repository and temporary files: in particular under `/etc`, `/boot`, `/usr`, `/var` and `/run`, and runtime writes to `/proc/sys` and `/sys` (hugepages, sysctl);
   - loading or unloading kernel modules (`modprobe`, `rmmod`); SELinux state (`setsebool -P`, `semanage`, policy modules); firewall and network settings (firewalld, NetworkManager);
   - a reboot;
   - anything that touches the real GPU (driver binding, vfio-pci), the bootloader (grubby, kernel arguments) or the initramfs (dracut);
   - every `bluevm-host` run as root and every real-host `check`;
   - any connection to the real `qemu:///system`, a read-only `virsh -r` included;
   - any mount (rule 8).

   Read-only inspection of the real host is a manual step with the owner's go-ahead, recorded in PROGRESS, and never part of a test.
7. **sudo and passwords.** sudo cannot ask for a password inside Claude Code's command tool: the tool has no terminal (`sudo: a terminal is required to read the password`), and sudo's cached credential belongs to the terminal where the password was typed, so a sudo the owner ran elsewhere does not help. Never ask for the owner's password. If they type it into the chat anyway, do not repeat it, and tell them to change it ([section 6](#password-terlanjur-diketik-di-chat)). Never use `sudo -S`, an askpass helper, a `NOPASSWD` rule or any other way around the prompt. For an approved sudo step, show the exact command; the owner pastes it into their own Terminal window (step 3.1, or **Terminal > New Terminal** in VS Code) and pastes the output back. For a long output of a command that asks nothing, append `2>&1 | tee ~/bluevm-<step>.txt` and read the file; let the owner run `dnf` commands plainly and report the end of the output. The only password prompts Claude may cause itself are polkit **Authentication Required** windows (udisksctl, virt-manager or virsh on `qemu:///system`, pkexec), each for a step approved under rule 6 and each announced beforehand.
8. **Hard limits.**
   - Never install an NVIDIA driver on the host (akmod-nvidia, RPM Fusion packages, NVIDIA's installer), never enable RPM Fusion or GNOME's "Third-Party Repositories", and never add a repository other than the VS Code one of step 3.4 without the owner's approval ([Tahap 9](PANDUAN-DUALBOOT.md#jangan-pasang-driver-nvidia-di-fedora)).
   - Never write to the Windows partition or to the backup drive. Mount them only with the owner's go-ahead and read-only (`udisksctl mount -b <dev> -o ro`; then `findmnt -no OPTIONS -S <dev>` must start with `ro,`), and unmount them afterwards. Never run `ntfsfix`, `fsck` or any other disk repair.
   - Never run `virsh nodedev-detach` on the RTX while the host runs, and never suggest it for libvirt's "must be manually detached from the host" refusal ([FASE4 section 19.6](rancangan/FASE4-BLUEVM-HOST.md#196-open-after-the-seventh-verification), R7-H-03).
9. **Privacy of recorded output.** Record host findings as facts (for example "wheel: ya, libvirt: tidak"), not as raw dumps. Before anything goes into the repository, PROGRESS included, write the Fedora user name as `<user>`, home and media paths as `~` and `/run/media/<user>`, and drop volume labels, MAC and IP addresses, hostnames, serial numbers, the machine-id and filesystem or host UUIDs. The user name can be the owner's real name (Tahap 9 "About You"), and `id -nG` prints it as the first group.
10. **Commit and push.**
    - Only on branch `bluevm`, only when all tests pass (every blueVM test on both XML backends, and the full suite with no failure beyond the recorded Fedora baseline), and only after a privacy check of the diff against rule 9's list, plus names and e-mail addresses.
    - Use the identity the owner gave (section 4.3); never invent one. Before committing, check that `git config user.name` and `git config user.email` are not placeholders such as `NAMA KAMU` or `ID+USERNAME@...`. If the owner chose UTC commit times (section 2.4), commit with `TZ=UTC git commit ...`, so that the author and committer dates carry `+0000`. If the first message does not say whether commits use UTC, ask before the first commit on Fedora; a pushed commit cannot be rewritten.
    - Never commit to `main`, never force-push, never commit secrets.
    - Before any push that adds or changes files under `.github/workflows` (the first push from Fedora, or a push after an upstream merge), check that `gh auth status` lists `workflow` under "Token scopes". If it does not, ask the owner to run `gh auth refresh -h github.com -s workflow` in their own Terminal and to approve it in the browser. Without that scope GitHub refuses the push: "refusing to allow an OAuth App to create or update workflow `.github/workflows/ci.yml` without `workflow` scope".
    - Never kill a running `git fetch`, `git push` or `gh` command; run them with a generous timeout or in the background. gh 2.108.0 and later sign in with expiring credentials by default and rotate them on every refresh, and an interrupted refresh can lose the login (Fedora 45 had gh 2.104.0 when checked, where expiring credentials are opt-in; `gh auth status` shows whether the login is refreshable). If `gh auth status` then reports a missing or invalid login, ask the owner to repeat step 3.3 in their own Terminal.
    - A push runs `ci.yml` and `pre-commit.yml` on GitHub, if Actions are enabled for the repository (a new repository, not a GitHub fork: it was empty when checked); `codespell.yml` runs only on pull requests and on manual dispatch. `pre-commit.yml` is expected to fail on every push while `virtinst/bluevm/artifacts.py` stays unformatted (rule 4, the owner's interim decision), and GitHub e-mails the owner about the failed run (section 2.1 prepares them). Leaving the file out of the commit is no way around it: `virtinst/bluevm/meson.build` lists it, so `ci.yml`'s `meson dist` would break instead. `ci.yml` also tries to upload a coverage report to Codecov, a third-party service. Record the first run's results in PROGRESS, and put the choice to the owner (section 5): exclude that one file in `.pre-commit-config.yaml` with a `# blueVM:` comment, limit or disable the workflows on this repository, or accept the failed runs; and whether the Codecov upload is wanted. Never offer to change `artifacts.py` itself.
11. **Working style**, approved by the owner on 21 December 2026:
    - Mutation testing is targeted: about 20–30 planted bugs in the riskiest logic of a slice, run on one XML backend. Both backends run in the coordinator's full verification.
    - Every slice is still checked by one independent verifier. A second verifier is called only for major findings; minor findings are fixed and then checked with the full automated tests.
    - A design review stops once no major issue remains; the implementing slice closes the remaining minor ones.
    - Run more lanes in parallel where file ownership is disjoint, for example W2 right after the W1 fix, and S2, S3 and S6 together after S1.
    - Unchanged: tests never read the real PC, and the coordinator runs the full verification itself.
12. **Owner decisions** that are still open: [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik), [FASE4 section 17](rancangan/FASE4-BLUEVM-HOST.md#17-decisions-only-the-owner-can-make) and [FASE3 section 11](rancangan/FASE3-WIZARD.md#11-owner-decisions). Until the owner decides, implement the cautious default written there. Two matter early: the git identity, if it was not given yet, and CB-7 (the `README.md` rename) before any `git merge upstream/main`. The move adds two: the failing `pre-commit.yml` with the Codecov upload (rule 10), and the `CLAUDE.md` start instruction (section 4.1).

### 4.3 Getting the checkout ready

**Which copy is newest.** Do this first. Compare `git log -1` (if Windows committed) and the checkpoint dates in PROGRESS with what the owner's first message says about the last Windows report. If Claude on Windows changed files after its final report (section 2.3), the copy came from the older Tahap 1.1 backup, or it is not the copy the report named as newest, compare this checkout with the other copies before any work: GitHub, `blueVM-terbaru` on the backup drive, and in Jalur A the folder on the Windows partition. Mount drives only read-only and with the owner's go-ahead (rule 8), compare with `diff -rq --exclude=.git` (after the raw-copy repair below), and ask the owner which copy to keep.

**Git identity.** The owner gives the name, the noreply address and the commit-time choice (UTC or local) in the first message, or later in the chat. Read them back, and set them only after the owner confirms, repo-locally in `~/blueVM`: `git config user.name "<name>"` and `git config user.email "<address>"`. If the owner knows only their GitHub user name, `gh api user --jq '.id, .login'` (after step 3.3) gives the id for `<id>+<login>@users.noreply.github.com`. The identity never goes into a tracked file.

**Cara 1 (GitHub clone).** Symlinks and file modes are already right. Add the upstream remote if `git remote -v` lacks it:

```bash
git remote add upstream https://github.com/virt-manager/virt-manager.git
git fetch upstream
```

Do not merge yet. Upstream `main` was about 8 commits ahead when last checked (among them an xmletree fix for serializing unprefixed names), and a merge may conflict on `README.md` (CB-7).

**Cara 2 or 3 (raw copy).** A folder copied from Windows keeps that checkout's git settings: `core.symlinks=false`, `core.filemode=false`, `core.ignorecase=true` and `core.autocrlf=false` (no tracked or changed text file has CRLF line endings, so no conversion is needed). Its five tracked symlinks (`data/hicolor`, `tests/testdriver.xml` and `tests/data/urldetect/debian/buster/main/installer-{arm64,ppc64el,s390x}`) are small text files that hold the target path, and a copy from NTFS or exFAT may make every file executable. Repair it before running anything. This script is untested; read it before running it:

```bash
cd ~/blueVM
git config core.symlinks true
git config core.ignorecase false
git ls-files -z --stage | while IFS= read -r -d '' entry; do
  mode=${entry%% *}; path=${entry#*$'\t'}
  case $mode in
    120000) rm -f -- "$path" && git checkout -- "$path" ;;
    100755) chmod 755 -- "$path" ;;
    100644) chmod 644 -- "$path" ;;
  esac
done
git ls-files -z -o --exclude-standard | xargs -0 -r chmod 644 --
chmod 755 bluevm-host
find . -path ./.git -prune -o -type d -print0 | xargs -0 chmod 755
git config core.filemode true
ls -l tests/testdriver.xml data/hicolor
git fsck --no-dangling
git diff --summary | grep 'mode change'
git status --short
```

Expected: both `ls -l` entries are symlinks (`->`), `git fsck` reports no error, the `grep` prints nothing, and `git status` lists only the blueVM work. If Windows committed nothing, that is the staged rename `README.md -> README.virt-manager.md`, the modified upstream files where blueVM hooks in (for example `virtManager/manager.py`, `virt-manager.spec.in` and several `meson.build` files) and the untracked blueVM files. When this was written, `bluevm-host` and its meson template `data/bluevm/bluevm-host.in` were the only untracked files starting with `#!`; the template stays 644, because meson installs the configured script with `install_mode: 'rwxr-xr-x'`. If the wave added other scripts, list the untracked files whose first line starts with `#!`: `git ls-files -z -o --exclude-standard | xargs -0 -r awk 'FNR == 1 && /^#!/ { print FILENAME }'`. Then set `origin`: if `git remote -v` lists none, `git remote add origin https://github.com/multi-moon-project/bluevm.git`; if Windows added one before a failed push, `git remote set-url origin https://github.com/multi-moon-project/bluevm.git`. README's smoke command `test://$PWD/tests/testdriver.xml` goes through the `tests/testdriver.xml` symlink, so it fails until this repair has run; section 4.7 uses the real path. SELinux labels should be normal after a copy in GNOME Files; if denials appear for files in the copy, `restorecon -Rv ~/blueVM` relabels them. Never use `cp -a` from the NTFS mount.

**An archive instead of a folder.** If the owner brought a zip or another archive (a cloud backup, step 2.2), extract it to `~/blueVM`, check that `.git` came along, and treat the result as a raw copy.

**If `~/bluevm.bundle` exists**, a clone from it has real symlinks and modes without any repair: `git clone -b bluevm ~/bluevm.bundle ~/blueVM-bundle`, then `git -C ~/blueVM-bundle remote set-url origin https://github.com/multi-moon-project/bluevm.git` and `git -C ~/blueVM-bundle remote add upstream https://github.com/virt-manager/virt-manager.git`. Compare it with the repaired copy (`diff -rq --exclude=.git ~/blueVM ~/blueVM-bundle`); work that was never committed exists only in the copy. Ask the owner before renaming or deleting either folder.

**If the commit exists but was never pushed**, push it once the baseline is recorded and everything passes, after the workflow-scope check of rule 10: `git push -u origin bluevm`. **If nothing was committed on Windows**, commit here under the same conditions, once the owner has given and confirmed the identity: `git switch -c bluevm`, review and stage the files from `git status`, commit, then push. With `core.filemode=true` the mode 755 of `bluevm-host` is recorded as `100755`; on Windows the same mode needed `git add --chmod=+x bluevm-host`.

**PROGRESS after the move**, whatever Cara was used:

- When you first update PROGRESS here, replace the dated freeze note that section 2.1 step 3 put at the top of PROGRESS and in "Rencana kerja sampai pindah ke Fedora" with a dated note that development continues on Fedora.
- Once `git fetch origin` shows `origin/bluevm` at the commit the owner's first message names, or after your own first push from Fedora, tick the push items: "Buat repo blueVM sendiri dan push sebagai `origin`" under Fase 0, the commit-and-push item of "Rencana kerja sampai pindah ke Fedora", and the one at the end of the batch list. The freeze rule of section 2.3 left them unticked on Windows.

### 4.4 Lint tools

The gate uses the versions pinned in `.pre-commit-config.yaml`: ruff 0.12.0 and black 25.1.0, in the same venv path as on WSL. Fedora's own ruff (0.16.9) and black (26.5.1) must not judge the gate.

```bash
python3 -m venv ~/.local/share/bluevm-lint
~/.local/share/bluevm-lint/bin/python -m pip install ruff==0.12.0 black==25.1.0
~/.local/share/bluevm-lint/bin/ruff --version
~/.local/share/bluevm-lint/bin/black --version
```

- This needs no root and no approval (rule 6; the owner's first message allows it). pip downloads ruff, black and black's few pure-Python dependencies (click, mypy_extensions, packaging, pathspec and platformdirs) from PyPI. black 25.1.0 has a pure-Python wheel (`py3-none-any`, `requires_python >= 3.9`), and ruff 0.12.0 ships `py3-none` manylinux wheels.
- Fedora 45 runs Python 3.15 by default. Whether black 25.1.0 behaves on 3.15 is untested. If it does not, rebuild the venv with `python3.14 -m venv` after `sudo dnf install python3.14`, which is a package install under rules 6 and 7.
- Do not activate the venv for pytest: it lacks the system `gi` and libvirt bindings. Call ruff and black by their full path.
- Run ruff with `--no-cache`: `.gitignore` does not list `.ruff_cache`.
- pylint (4.0.9 on F45) and codespell come from the Fedora packages of section 3.7.

### 4.5 Tests and the gate

These are the commands of [FASE4 section 12.6](rancangan/FASE4-BLUEVM-HOST.md#126-gate-run-in-wsl-t-23), run natively from the repository root:

```bash
cd ~/blueVM
export PYTHONDONTWRITEBYTECODE=1
VIRTINST_XML_BACKEND=libxml2 python3 -m pytest -p no:cacheprovider tests/test_bluevm_*.py -q
VIRTINST_XML_BACKEND=etree python3 -m pytest -p no:cacheprovider tests/test_bluevm_*.py -q
python3 -m pytest -p no:cacheprovider tests -q
python3 -m pytest -p no:cacheprovider tests/test_dist.py -k "not appstream" -q
python3 -m pytest -p no:cacheprovider -p tests.bluevm_propcheck tests/test_bluevm_*.py -q
L=~/.local/share/bluevm-lint/bin
$L/ruff check --no-cache <new and changed .py files except virtinst/bluevm/artifacts.py> bluevm-host data/bluevm/bluevm-host.in
$L/black --check <new and changed .py files except virtinst/bluevm/artifacts.py> bluevm-host data/bluevm/bluevm-host.in
codespell <new and changed code, test and .ui files except virtinst/bluevm/artifacts.py> bluevm-host data/bluevm/bluevm-host.in
git ls-files -s bluevm-host | grep -q '^100755 ' && echo OK
meson setup build
PYTEST_ADDOPTS="-p no:cacheprovider" meson test -C build
D=$(mktemp -d) && meson install -C build --destdir "$D" && find "$D" -path '*bluevm*'
```

- `VIRTINST_XML_BACKEND` selects `libxml2` or `etree`; unset, libxml2 is used when it imports. Run the blueVM tests on both.
- The explicit ruff, black and codespell lists are the file set PROGRESS records for the coordinator's last verification, plus files added since. On a raw copy every blueVM file is untracked, so "new" covers all of them; `virtinst/bluevm/artifacts.py` is still never on these lists (rule 4). Tree-wide runs do see it: `meson test`'s pylint and codespell steps cover the whole `virtinst` directory, and GitHub's pre-commit checks every file. Judge those as deltas against the recorded baseline, and never fix that file.
- `tests/test_dist.py` is collected only when named. It runs `meson setup`, checks the POT strings and the `.ui` files (GTK 3.22, ATK names), and calls `appstream-util validate` without `--nonet`. The gate keeps `-k "not appstream"`, as section 12.6 does. On Fedora `appstream-util` is installed (section 3.7), so one run without `-k` is a new data point. It needs the network, because the validator checks the https screenshot URLs. Record its result in PROGRESS; its failure does not fail the gate.
- codespell runs on code, test and `.ui` files only, as the WSL gate did, until the owner decides the codespell item under [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik): it flags dozens of Indonesian words in `README.md` and `docs/*.md`.
- `meson test` runs pylint, pytest and codespell. Its pytest step does not pass `-p no:cacheprovider`, and `.pytest_cache` is not in `.gitignore`, hence `PYTEST_ADDOPTS`; otherwise delete `.pytest_cache` afterwards. Judge its pylint step as a delta against a newly recorded baseline: the version changed from 4.0.5 to 4.0.9. With `python3-dogtail` and `python3-pyatspi` installed, the upstream import errors from `tests/uitests` may go away; this is not verified.
- Compare the `meson install` list with the three blueVM `%files` lines of `virt-manager.spec.in`: `%{_bindir}/bluevm-host`, `%{_datadir}/polkit-1/actions/org.bluevm.host.policy` and `%{_prefix}/lib/tmpfiles.d/bluevm.conf`. The `ci.yml` RPM build fails if they do not match.
- `tests/test_bluevm_ui.py` (and later `tests/test_bluevm_*_ui.py`) need the GTK 3 typelibs, which the virt-manager RPM of section 3.7 pulls in, but no display: `tests/conftest.py` only calls `gi.require_version("Gtk", "3.0")` and `gi.require_version("Gdk", "3.0")`. A missing display never skips them, and pytest needs no `xvfb-run`. Without the typelibs, conftest collects nothing from these files and says why in the summary. Xvfb (section 3.7) is only for a scripted GUI smoke run outside pytest, like the WSL smoke run, so that it does not take over the owner's screen.
- Do not run `pytest --uitests` (the dogtail suite takes over the owner's desktop), `tests/test_urls.py` or `tests/test_inject.py` (live network or system) without the owner's agreement. The isolation check below only collects `tests/test_urls.py`: its `-k` filter deselects every test in it, so it uses no network.
- Isolation check (HERM-1-LOG, 21 Dec 2026). `tests/conftest.py` collects `tests/test_urls.py` only when it is named, and that module removes `VIRTINST_TEST_SUITE` when it is imported. No blueVM test may write below the real home: the isolation fixture covers the bluevm-host test modules, and the other blueVM test modules wrote nothing there in the WSL gate (F3 in PROGRESS). Run it once on Fedora; `find` must print nothing:

  ```bash
  H=$(mktemp -d)
  env -u XDG_CACHE_HOME HOME="$H" python3 -m pytest -p no:cacheprovider -q tests/test_urls.py tests/test_bluevm_*.py -k "bluevm and not testURL and not test001BadURL"
  find "$H" -mindepth 1
  rm -rf "$H"
  ```
- `dnf builddep` does not help: `virt-manager.spec.in` cannot be parsed (`Version: @VERSION@`), and even the generated spec only lists the four BuildRequires. The runtime dependencies come from `dnf install virt-manager`, whose Fedora 45 spec has the same Requires as this repo's spec.

### 4.6 The first Fedora baseline

Record the real numbers as the Fedora baseline in PROGRESS before judging any failure.

- **The WSL record.** Use the final numbers PROGRESS records for this wave; the last record before it was 1376 passed, 5 failed and 4 skipped in the full suite, with 769 blueVM tests passing on both backends (721 without GTK). The 5 failures were environmental: `test_urldetect::test_debian` and `test_cli` 0059, 0131, 0132 and 0134 (`FileNotFoundError: cpio`). `test_debian` has two candidate causes. It failed at the `installer-s390x` tree, which in the Windows checkout is a symlink stored as a text file; that cause is a hypothesis from reading the test. PROGRESS ([Fase 0](PROGRESS.md#fase-0-persiapan), the upstream baseline) attributes the failure to the osinfo-db version instead. Settled on Fedora on 22 December 2026: a clone with `core.symlinks=false` fails at the same `installer-s390x` tree, and passes once the symlinks are real, with the same osinfo-db. The skips were the `test_cli` checks "version < 12.1.0" and "version < 12.7.0" and two `test_checkprops` tests that skip when another test failed or was skipped.
- **Result, 22 December 2026:** 1804 passed, 0 failed, 3 skipped, as predicted below. The details are in PROGRESS.
- **Prediction for Fedora 45 (written before the first run).** With real symlinks, `cpio` and Fedora's own osinfo-db, all five failures should pass. libvirt 12.6.0 runs the 12.1.0-gated test, while the 12.7.0-gated one stays skipped, because 12.7.0 is not in Fedora 45, so `test_checkprops` still skips twice: about 0 failures and 3 skips. If the symlink hypothesis is right, a raw copy whose symlinks were not repaired still fails `test_debian`.
- **New in this environment.** The first run under Python 3.15: CPython 3.15 still has `subprocess._USE_POSIX_SPAWN` and `Popen._execute_child`, which the isolation fixture patches (read in the source, not run). The first run as a normal user: WSL ran as root. [FASE4 section 12.1](rancangan/FASE4-BLUEVM-HOST.md#121-isolation-rules) records that the tests run as root in WSL and in the CI container, and models unprivileged runs through `make_env(euid=1000)`. On Fedora the capability-probe test (`test_bluevm_hostrun_prologue_runtime` in `tests/test_bluevm_hostrun.py`, which probes whether a lowered hard rlimit can be raised again) takes its non-root branch for the first time here; check that this branch still asserts the prologue state. `tests/__init__.py` forces `LANG=en_US.UTF-8`; upstream CI installs `glibc-langpack-en` for it, and a Workstation very likely has all langpacks.
- **Upstream's own CI.** The "Test on fedora:latest" workflow (root, no GTK, dependencies from the built RPMs) passed on 20 December 2026, when `fedora:latest` pointed at the Fedora 45 image (medium confidence).

### 4.7 Running the app from the checkout

- virt-manager is a single-instance application (`org.virt-manager.virt-manager`). If another copy runs, for example the RPM one from the GNOME menu, `./virt-manager` only activates it, prints "Connected to remote app instance." and the blueVM menu never appears. First check that `pgrep -af '[v]irt-manager'` prints nothing. The brackets keep the pattern from matching the shell that runs the check; `pgrep -x virt-manager` would miss the checkout, which runs as `python3` through `#!/usr/bin/env python3`.
- **Start the app in the background** (the command tool's background mode, or `./virt-manager ... > ~/bluevm-gui.log 2>&1 &`) and read its `--debug` output afterwards. `--debug` implies `--no-fork`, so a foreground call blocks until the window closes, and the tool's timeout would kill the app.
- **Claude cannot click.** The owner selects the connection and opens the menu item. Say beforehand which windows will appear. For the result, the owner presses Shift+Print, which makes GNOME save the whole screen to `$(xdg-user-dir PICTURES)/Screenshots/` (file names start with `Screenshot`); when the owner says it is there, read the newest file in that folder. A phone photo does not reach this session: if the screenshot fails, ask the owner to type what the window shows. Screenshots stay out of the repository (rule 9).
- An isolated smoke run, with no real host, no polkit prompt and no saved URIs (`--test-options=first-run` uses a memory GSettings backend and a temporary keyfile):

  ```bash
  ./virt-manager --debug --test-options=first-run --connect "test://$PWD/tests/data/testdriver/testdriver.xml"
  ```

  Select the connection, then **blueVM > Host Check...** (without a selected connection it shows "No connection is selected."). The run writes the gitignored `data/gschemas.compiled`. Without `--test-options=first-run`, saved autoconnect URIs are opened even with `--connect`, including a `qemu:///system` that the RPM virt-manager may have added.
- A fake KVM connection on a blueVM fixture (Host Check's behaviour on it in the GUI has not been tried):

  ```bash
  ./virt-manager --debug --test-options=first-run --connect "$(tests/magicuri.py qemu:///system --driverxml tests/data/testdriver/bluevm-amd.xml)"
  ```

- A GUI smoke run on the Fedora display is a manual check, never a hardware verification.
- `./bluevm-host --help` is safe and shows which subcommands exist in the current tree. `./bluevm-host check` reads the real host, so it needs the owner's go-ahead; `sudo ./bluevm-host ...` needs explicit approval for that exact command, and the owner runs it (rule 7).

### 4.8 The real host: read-only first, always with approval

The first line below only prints versions for the baseline record. Everything after it reads the real host: ask first, and record the results in PROGRESS as facts (rule 9).

```bash
cat /etc/fedora-release; python3 --version; uname -r
rpm -q git-core cpio dnf5-plugins gnome-boxes virt-manager libvirt-daemon-kvm libvirt-daemon-config-network qemu-kvm edk2-ovmf swtpm swtpm-tools python3-libvirt
systemctl is-enabled virtqemud.socket virtnetworkd.socket virtstoraged.socket virtnodedevd.socket
systemctl is-active virtqemud.socket
id -nG
lsmod | grep -E '^kvm'; ls -l /dev/kvm; virt-host-validate qemu
rpm -qa | grep -i -E 'nvidia|akmod'; dnf repolist --enabled; lspci -nnk -d 10de:
```

- **This output is post-install.** Steps 3.2 and 3.7 already installed git, gh, virt-manager and virt-manager's weak dependencies (`(libvirt-daemon-kvm or libvirt-daemon-qemu)` and `libvirt-daemon-config-network`; dnf5's `install_weak_deps` defaults to true), and such an install can also enable the libvirt sockets through Fedora's presets and define the default NAT network. Before answering design item H-7 (whether a clean F45 Workstation has the libvirt stack, and the socket state) or checklist step A.5, recover the pre-install state: `~/bluevm-sebelum-pasang.txt` from step 3.1 (made before step 3.7; if it was made after step 3.2, its `git-core` line may already be post-install); otherwise `rpm -qa --last`, and `dnf history list` with `dnf history info <id>` for the 3.7 transaction.
- **Expected on a clean Workstation, medium confidence** (inferred from the Fedora 45 comps and kiwi files, not checked on an installed system): git, cpio, dnf5-plugins and the libvirt/QEMU/OVMF/swtpm stack, pulled in by GNOME Boxes, but not virt-manager. `id -nG` contains `wheel`; record only that and whether `libvirt` is listed.
- **The NVIDIA check.** `rpm -qa | grep -i -E 'nvidia|akmod'` may print `nvidia-gpu-firmware`: stock Fedora firmware that nouveau uses (linux-firmware recommends it), and expected. Only akmod-nvidia, kmod-nvidia*, xorg-x11-drv-nvidia* or nvidia-driver packages, or an RPM Fusion or NVIDIA repository in `dnf repolist --enabled`, count as a breach of Tahap 9. The RTX is on nouveau (`lspci -nnk -d 10de:`).
- **libvirt** runs modular daemons with socket activation. Do not follow guides that start the monolithic `libvirtd`; the Fedora quick-docs page "Virtualization – Getting Started" is outdated. If the sockets are inactive right after a package install, a reboot or this loop starts them. It changes the host and needs sudo, so ask first, and the owner runs it (rule 7):

  ```bash
  for drv in qemu interface network nodedev nwfilter secret storage; do sudo systemctl start virt${drv}d{,-ro,-admin}.socket; done
  ```

- **qemu:///system.** Host PCI and USB devices need the privileged system connection; GNOME Boxes normally uses `qemu:///session`, so its VMs do not appear in virt-manager. The libvirt polkit policy gives `org.libvirt.unix.manage` the value `auth_admin_keep`, and on Fedora an administrator is a member of `wheel`: the owner types their own password in the polkit window, the authorization is kept for a short time, and no group is needed. Joining the `libvirt` group is root-equivalent (Red Hat Bugzilla 1284447) and stays the owner's decision (O-7).
- **The first real Host Check**, with the owner's approval: start `./virt-manager --debug --connect qemu:///system` in the background (section 4.7). Announce the polkit window **Authentication Required** with libvirt's message "System policy prevents management of local virtualized systems". The owner types the password there, selects the connection, opens **blueVM > Host Check...** and takes a screenshot (section 4.7). Record what it shows, item by item.
- **The Tahap 7 checks** of the dual-boot guide (Secure Boot state, IOMMU groups, iGPU memory, `free -h`) exist only as photos on the owner's phone; the first message carries at most a summary. When exact values are needed, re-run those read-only commands here with the owner's go-ahead.
- **Real node-device XML for fixtures**, with approval, over a read-only connection: `virsh -r -c qemu:///system nodedev-list --cap pci`, then `virsh -r -c qemu:///system nodedev-dumpxml <name>` for the RTX 3070 Ti functions, the bridges in its IOMMU group and the iGPU functions. A read-only connection needs no password (polkit `org.libvirt.unix.monitor`), and libvirt enforces it. Redact as rule 9 says before anything goes into the repo. This replaces the invented product IDs of `tests/data/testdriver/bluevm-amd.xml` with a fixture from real data (PROGRESS item "Data uji hardware acuan").
- **Firmware.** edk2-ovmf on Fedora 45 ships its descriptors in `/usr/share/qemu/firmware/`; the highest priority one, `30-edk2-ovmf-4m-qcow2-x64-sb-enrolled.json`, is Secure Boot with the Microsoft keys enrolled. Installing the KVM stack always brings swtpm and OVMF.
- **The hardware checklist** is [FASE4 section 14](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host).
  - **Precondition, done on 22 Dec 2026.** The section 14 rows of [FASE4 section 19.6](rancangan/FASE4-BLUEVM-HOST.md#196-open-after-the-seventh-verification) (R7-H-03 for F.3, R7-H-04, R7-H-05 and R7-H-10) are fixed, and an independent review of the whole checklist was applied ([section 19.7](rancangan/FASE4-BLUEVM-HOST.md#197-changes-after-the-review-of-the-hardware-checklist)). Every virsh command there says `virsh -c qemu:///system`; do not assume membership of the `libvirt` group, which stays the owner's decision (O-7, rule 6).
  - **What changes the host.** Parts A, B, H and J only read: A, H and J partly with sudo, and B is a dry run. Parts B to I run the installed `bluevm-host`, so the blueVM RPM is installed after part A, which is a host change: it replaces Fedora's `virt-manager` packages, and the checklist names the way back. Parts C–G change the host. Part I can freeze the desktop and nothing depends on it: it is skipped unless the owner asks for it. The owner must be present and approve each step.
  - **Before part C**, the rescue entry of the GRUB menu is started once, because setup-vfio rebuilds the image of every installed kernel.
  - **A second way in**, ready before part C: the text console (Ctrl+Alt+F3, log in with the Fedora user name and password; back with Ctrl+Alt+F2, or Ctrl+Alt+F1 if that stays dark), tried once with the owner beforehand; or SSH from another computer, which means enabling `sshd`, a host change under rule 6 (keep it on the local network and turn it off afterwards). Keep the monitor on the motherboard output.
  - Record each result as "terverifikasi di hardware nyata" with the date, kernel, libvirt version, BIOS version and BIOS settings. Part J's tool transcripts feed S13.
- **For the wizard, before part D of the checklist and for the Windows install.** The wizard needs the Windows 11 ISO and the virtio-win ISO. virtio-win is not in the Fedora repositories: the stable ISO is at https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/stable-virtio/virtio-win.iso.

### 4.9 Recording the Fedora environment

The PROGRESS section [Lingkungan pengembangan dan cara membatalkannya](PROGRESS.md#lingkungan-pengembangan-dan-cara-membatalkannya) still describes WSL. Rewrite it for Fedora, in Indonesian, once the environment is set up, with an undo step for each item:

- the dnf transactions of steps 3.2, 3.4 and 3.7, with their IDs from `dnf history list` (undo: `sudo dnf history undo <id>`, run by the owner);
- `/etc/yum.repos.d/vscode.repo` and the imported Microsoft signing key (undo: delete the file, and remove the key with the tool of the installed rpm version; check whether that is `rpmkeys` on RPM 6 or `rpm -e gpg-pubkey-...` before it);
- Claude Code and its VS Code extension (undo, in this order: `/logout` inside Claude Code, which signs out and removes the stored login in `~/.claude/.credentials.json`; `code --uninstall-extension anthropic.claude-code`; `rm -f ~/.local/bin/claude; rm -rf ~/.local/share/claude`; then, only if the owner chooses, `rm -rf ~/.claude; rm -f ~/.claude.json`, which deletes settings, memory and session history);
- the gh login (`gh auth logout`);
- the repo-local git identity (`git -C ~/blueVM config --unset user.name`, and the same for `user.email`);
- the lint venv (`rm -rf ~/.local/share/bluevm-lint`);
- `~/bluevm-sebelum-pasang.txt` and any `~/bluevm-*.txt` transcripts.

Keep the open owner item about the WSL packages for Jalur A; in Jalur B they went with Windows 10, so record that instead.

## 5. Urutan pekerjaan di Fedora

Setelah pesan pertama, Claude bekerja seperti di Windows. Rinciannya tidak diulang di sini; ikuti tautannya. Setiap langkah yang mengubah Fedora, me-restart PC, atau menyentuh GPU, menu boot, atau initramfs selalu menunggu izinmu, satu per satu. Tugasmu: menjawab pertanyaan Claude, menjalankan sendiri perintah `sudo` yang sudah kamu setujui, mengklik menu yang diminta Claude, dan hadir saat PC perlu di-restart.

> **Cara menjalankan perintah yang butuh sudo**
>
> Claude tidak bisa mengetikkan password-mu, dan memang tidak boleh. Untuk setiap langkah `sudo` yang sudah kamu setujui:
>
> 1. Claude menampilkan perintah persisnya, menjelaskan akibatnya, dan cara membatalkannya.
> 2. Kamu membuka jendela Terminal sendiri (seperti di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal), atau lewat menu **Terminal > New Terminal** di VS Code), menempel perintah itu, lalu mengetik password Fedora-mu di sana.
> 3. Setelah selesai, salin tulisan yang muncul (blok dengan mouse, lalu **Ctrl+Shift+C**) dan tempel ke Claude. Untuk hasil yang panjang, Claude bisa menambahkan bagian `| tee ~/bluevm-....txt` ke perintahnya, supaya hasilnya tersimpan di file yang bisa dibacanya.
>
> Jendela **Authentication Required** juga bisa muncul dari langkah Claude sendiri, misalnya saat blueVM tersambung ke sistem virtualisasi Fedora. Itu boleh, asalkan Claude sudah memberitahumu sebelumnya. Password tetap hanya diketik di tempat yang disebut di **Aturan aman** di awal [bagian 3](#3-di-fedora-menyiapkan-tempat-kerja-bluevm): layar login Fedora, Terminal, atau jendela seperti itu, tidak pernah di chat.

1. **Baseline tes Fedora.** Claude menyiapkan alat pemeriksa kode (lint) di folder pribadimu tanpa sudo, menjalankan semua tes, lalu mencatat hasilnya di PROGRESS sebagai patokan baru. Hasil di Fedora boleh berbeda dari WSL; yang penting tercatat apa adanya. Langkah ini tidak mengubah sistem.
2. **Host Check di host asli, read-only.** Claude membuka blueVM dari folder `~/blueVM`. Muncul jendela **Authentication Required** dengan tulisan seperti *System policy prevents management of local virtualized systems*. Itu memang diharapkan di langkah ini, jadi ketik password Fedora-mu di jendela itu. Lalu kamu memilih koneksi **QEMU/KVM**, membuka menu **blueVM > Host Check...**, dan mengambil tangkapan layar: tekan **Shift+Print Screen** (tombol **Print Screen** kadang tertulis **PrtSc**). Seluruh layar tersimpan otomatis sebagai gambar di folder **Screenshots** di dalam folder **Pictures**. Tulis ke Claude bahwa tangkapan layarnya sudah ada, dan Claude membuka gambar terbaru di folder itu. Foto dari HP tidak bisa dibaca Claude di PC; kalau tangkapan layar tidak berhasil, ketik saja isi jendela Host Check ke Claude. Claude juga memeriksa paket dan layanan virtualisasi yang sudah terpasang. Semuanya hanya membaca. Ini bagian dari verifikasi akhir Fase 2 di hardware baru ([PROGRESS](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora)).
3. **Data uji dari hardware asli.** Dengan izinmu, Claude mengambil data perangkat dari libvirt lewat koneksi baca saja (tanpa password) untuk RTX 3070 Ti, iGPU, dan jembatan PCIe di IOMMU group yang sama, untuk menggantikan data uji yang memakai ID karangan. Hanya membaca. Nomor seri, nama PC, dan nama penggunamu dihapus sebelum data itu masuk repo.
4. **Sisa wizard dan `bluevm-host`.** Wizard W2, lalu W4, W5, dan W6 ([rancangan wizard, bagian 7](rancangan/FASE3-WIZARD.md#7-slices)), dan `bluevm-host` S2 sampai S12 ([rancangan Fase 4, bagian 13](rancangan/FASE4-BLUEVM-HOST.md#13-work-order-slices)). Semuanya dites dengan host tiruan, jadi tidak mengubah Fedora. Status tiap bagian dicatat di PROGRESS ([Fase 3](PROGRESS.md#fase-3-wizard-vm-passthrough), [Fase 4](PROGRESS.md#fase-4-helper-host-bluevm-host-dan-hook-libvirt)).
5. **Checklist uji hardware** ([rancangan Fase 4, bagian 14](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host)). Butir checklist yang tercatat perlu diperbaiki sudah dibereskan pada 22 Desember 2026, dan hasilnya sudah dicek pemeriksa independen. Bagian A, B, H, dan J hanya membaca (sebagian butuh sudo, dan B hanya simulasi). Setelah bagian A, paket blueVM dipasang dan menggantikan paket virt-manager dari Fedora; ini bisa dikembalikan dengan satu perintah. Bagian C sampai G mengubah Fedora, misalnya mengikat RTX 3070 Ti ke vfio-pci dan memasang hook libvirt, dan butuh restart. Bagian I bisa membuat desktop macet dan tidak dibutuhkan apa pun, jadi dilewati kecuali kamu memintanya. Semuanya dikerjakan bersamamu, dengan izin untuk setiap langkah. Bagian yang kamu jalankan sendiri ditulis langkah demi langkah di [BLUEVM-HOST.md](BLUEVM-HOST.md).

   Sebelum bagian C, kita coba dulu sekali menyalakan PC lewat entri **rescue** di menu GRUB. Itu jalan pulang kalau desktop tidak muncul setelah RTX 3070 Ti diikat ke vfio-pci. Siapkan juga jalan masuk kedua ke PC, untuk berjaga-jaga kalau desktop macet, dan biarkan monitor tetap di port motherboard:
   - **Konsol teks**, tanpa memasang apa pun: tekan **Ctrl+Alt+F3**, lalu login dengan nama pengguna dan password Fedora-mu. Kembali ke desktop dengan **Ctrl+Alt+F2** (kalau layarnya tetap hitam, coba **Ctrl+Alt+F1**). Coba sekali bersama Claude sebelum bagian C.
   - **SSH**, hanya kalau kamu punya komputer lain: masuk ke PC ini dari komputer itu lewat jaringan rumah. Menyalakan SSH mengubah Fedora (membuka layanan login di jaringan), jadi Claude hanya melakukannya dengan izinmu, dan mematikannya lagi setelah selesai.

   Hasil checklist juga dipakai untuk bagian S13. Jangan pernah menjalankan `virsh nodedev-detach` ([alasannya](#libvirt-menyuruh-melepas-gpu-secara-manual)).
6. **Uji passthrough pertama dan Windows 11.** Setelah checklist: VM Windows 11 lewat wizard, driver resmi NVIDIA di dalam VM, Looking Glass, dan pemeriksaan fitur keamanan Windows (Secure Boot, TPM, VBS, dan HVCI) ([daftar di PROGRESS](PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora)). Setelah driver NVIDIA terpasang di Windows, dua langkah checklist (bagian F nomor 2 dan 4) diulang, untuk memastikan kartunya tetap sehat setiap kali VM dimatikan. Kabel monitor kedua ke RTX 3070 Ti baru dicolok setelah VFIO siap (lihat [Tahap 9](PANDUAN-DUALBOOT.md#langkah-bluevm-berikutnya)).

Keputusan yang masih menunggumu ada di [Butuh keputusan pemilik](PROGRESS.md#butuh-keputusan-pemilik). Sampai kamu memutuskan, Claude memakai pilihan paling hati-hati yang tertulis di rancangan. Dua keputusan dari perpindahan ini sudah dijawab pada 22 Desember 2026:

- **Pemeriksaan otomatis GitHub yang gagal.** File `virtinst/bluevm/artifacts.py` dikecualikan dari pemeriksaan gaya kode, tanpa mengubah isinya. Laporan cakupan tes boleh dikirim ke Codecov, layanan pihak ketiga yang dipakai pemeriksaan itu.
- **Petunjuk awal di CLAUDE.md.** Dibiarkan. File itu masih menyuruh setiap sesi Claude mulai dari antrean T0–T5, yang sudah diputuskan tidak dikerjakan (lihat PROGRESS). Claude mengikuti PROGRESS dan bagian 5 ini, bukan antrean itu.

## 6. Ada masalah?

### Password sudo ditolak

- `Sorry, try again.`: password salah ketik. Ketik pelan-pelan, dan pastikan **Caps Lock** mati.
- `... is not in the sudoers file`: akunmu bukan administrator. Berhenti dan tanyakan Claude.
- `sudo: a terminal is required to read the password`: perintah sudo dijalankan di tempat yang tidak bisa meminta password, misalnya oleh Claude. Jalankan perintah itu sendiri di jendela Terminal-mu ([bagian 5](#5-urutan-pekerjaan-di-fedora)).

### Password terlanjur diketik di chat

Kalau password Fedora-mu terlanjur terketik di chat Claude, di panel Claude di VS Code, atau di aplikasi Claude di HP, isi chat itu ikut tersimpan. Ganti password-nya: buka Terminal, ketik `passwd`, tekan **Enter**, lalu ikuti petunjuknya (password lama, lalu password baru dua kali; semuanya tidak terlihat saat diketik). Password baru ini dipakai untuk masuk ke Fedora dan untuk `sudo`. Setelah itu kabari Claude, tanpa menulis password-nya.

### dnf gagal

- `No match for argument: ...`: nama paket salah ketik atau tidak ditemukan. Salin ulang perintahnya dari dokumen ini. Kalau tetap muncul, kirim nama paket yang disebut ke Claude.
- Error unduhan (misalnya `Curl error`, `Cannot download`, atau `Status code: 404`): cek internet, tunggu beberapa menit, lalu ulangi perintah yang sama.
- dnf menunggu proses lain selesai, misalnya karena aplikasi Software sedang meng-update: tunggu saja. Jangan matikan PC dan jangan tutup Terminal secara paksa.
- dnf menanyakan kunci (`Importing OpenPGP key`): ikuti petunjuk di [3.1](#31-terminal-salin-tempel-sudo-dan-catatan-awal). Untuk **Visual Studio Code**, alamat kuncinya harus `https://packages.microsoft.com/keys/microsoft.asc`. Untuk kunci lain yang tidak kamu duga, jawab `N` dan tanyakan Claude.
- Error tentang kunci atau tanda tangan (misalnya tulisan dengan kata `GPG`, `signature`, atau `key`): berhenti dan tanyakan Claude. Jangan pernah memakai `--nogpgcheck` atau mengubah `gpgcheck`, walaupun internet menyarankannya.

### Claude Code tidak ditemukan atau tidak bisa login

- `claude: command not found`: tutup Terminal dan buka yang baru. Kalau masih, jalankan dua perintah ini; keduanya menambahkan folder `~/.local/bin` ke daftar tempat Terminal mencari program:

  ```bash
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> ~/.bashrc
  source ~/.bashrc
  ```

  Lalu coba `claude --version` lagi. Perintah `claude doctor` menampilkan diagnosis pemasangan; kirim hasilnya ke Claude lewat HP kalau masih gagal.
- Firefox tidak terbuka saat login: tekan `c` di Terminal untuk menyalin alamat login, lalu tempel di Firefox.
- Browser menampilkan kode: tempel kode itu di Terminal, di tulisan `Paste code here if prompted`.
- Login ditolak: pakai akun yang sama seperti di Windows. Claude Code butuh langganan Claude berbayar (misalnya Pro atau Max) atau akun Console. Untuk berganti akun, ketik `/logout` di Claude Code, lalu jalankan `claude` lagi.

### Ekstensi Claude tidak muncul di VS Code

- Ikon Claude baru muncul setelah ada file yang terbuka di editor. Buka `README.md` dulu.
- Ekstensi ini butuh VS Code 1.94 atau lebih baru. Cek dengan `code --version`. VS Code dari sumber paket Microsoft biasanya sudah versi terbaru; kalau belum, jalankan `sudo dnf upgrade --refresh code` (butuh sudo karena memperbarui program sistem).
- Sementara itu, Claude tetap bisa dipakai dari terminal VS Code: buka menu **Terminal > New Terminal**, ketik `claude`, lalu tekan **Enter**.

### Cara 1 gagal

- Terminal meminta `Username for 'https://github.com'`: tekan **Ctrl+C**, ulangi [langkah 3.3](#33-masuk-ke-github), lalu ulangi clone.
- `Remote branch bluevm not found`: push belum terjadi. Pakai Cara 2, dan kabari Claude.
- `Repository not found` atau `403`:
  - Akun GitHub yang login di Terminal bukan akun pemilik repo, atau alamatnya salah ketik. Cek akunnya dengan `gh auth status`, lalu salin ulang perintah clone.
  - Kalau `multi-moon-project` adalah organisasi (ini belum dicek), GitHub CLI mungkin belum diberi akses ke organisasi itu. Di Firefox, buka GitHub, klik foto profil > **Settings** > **Applications** > tab **Authorized OAuth Apps** > **GitHub CLI**. Di bagian **Organization access**, klik **Grant** (atau **Request**) di samping `multi-moon-project`, lalu ulangi clone.
- `destination path ... already exists`: folder `~/blueVM` sudah ada, misalnya dari Cara 2. Jangan hapus; tanyakan Claude.

### GitHub menolak push

Push dijalankan Claude, jadi pesan ini biasanya kamu lihat di laporan Claude.

- `refusing to allow an OAuth App to create or update workflow ... without workflow scope`: login GitHub di Fedora belum punya izin `workflow`. Jalankan sendiri `gh auth refresh -h github.com -s workflow` di Terminal, setujui di browser, lalu minta Claude mengulang push.
- `Repository not found` atau `403`: penyebabnya sama seperti di [Cara 1 gagal](#cara-1-gagal). Di Windows, aplikasi loginnya bernama **Git Credential Manager**, bukan GitHub CLI.

### Partisi Windows tidak bisa dibuka read-only

- `lsblk` tidak menampilkan partisi `ntfs` besar di SSD (sekitar `325G` sampai `376G`), atau FSTYPE-nya `BitLocker`: jangan dipaksa. Pakai Cara 1 atau Cara 2.
- `udisksctl mount` gagal karena jendela password ditutup: ulangi perintahnya dan ketik password Fedora-mu.
- `udisksctl mount` gagal dengan pesan lain: jangan mencoba opsi lain, dan jangan menjalankan program perbaikan disk dari Fedora. Salin pesannya, kirim ke Claude, dan sementara itu pakai Cara 2. Salah satu penyebab yang mungkin: Windows tidak dimatikan dengan benar, misalnya masih dalam hibernasi. Untuk menyingkirkan kemungkinan itu, nyalakan Windows lewat menu GRUB (atau **F11 > Windows Boot Manager**, seperti di [Tahap 9](PANDUAN-DUALBOOT.md#menu-pilihan-sistem-operasi)), tunggu sampai desktopnya tampil, pilih **Start > Power > Shut down**, lalu nyalakan lagi dan pilih Fedora.
- Partisi Windows terlanjur kamu klik di Files (terbuka read-write): jangan panik. Kalau Windows sudah dimatikan dengan benar, risikonya kecil. Jangan menyalin apa pun selagi partisi itu terbuka read-write. Tutup dulu dengan ikon eject (⏏) di kolom kiri, lalu buka ulang mulai langkah 3 Cara 3.
- `findmnt` menampilkan `rw,`: tutup partisi itu dengan perintah di langkah 6 Cara 3, lalu tanyakan Claude.

### Hard disk backup tidak bisa dibuka

Kalau hard disk backup tidak muncul di `lsblk`, atau `udisksctl mount ... -o ro` di Cara 2 gagal:

1. Klik ikon eject (⏏) kalau namanya masih ada di kolom kiri Files, cabut hard disk itu, colok ke port USB lain di panel belakang PC, lalu ulangi Cara 2 dari langkah 2.
2. Kalau tetap gagal, jangan menjalankan program perbaikan disk, dan jangan mengikuti saran internet untuk memaksanya terbuka. Salin pesannya dan tanyakan Claude.

Hard disk yang dulu dicabut dari Windows tanpa **Safely Remove** biasanya tetap bisa dibuka read-only.

### Muncul error saat menyalin

Kalau saat menyalin di Files muncul jendela error apa pun, **jangan klik Skip**. Klik **Cancel**, foto atau salin pesannya, lalu kabari Claude. Folder salinan yang belum lengkap di Home jangan dipakai dulu.

### Tes gagal hanya di Fedora

Itu bisa terjadi, dan bukan berarti PC-mu rusak. Fedora berbeda dari WSL: versi Python-nya lebih baru, dan tes berjalan sebagai pengguna biasa, bukan root. Claude mencatat hasil pertama sebagai patokan, lalu memeriksa setiap kegagalan. Jangan menjalankan tes dengan `sudo` supaya lolos, dan jangan memasang paket atas saran dari internet tanpa bertanya dulu.

### blueVM terbuka tanpa menu blueVM

Biasanya ada virt-manager lain yang sedang berjalan, misalnya **Virtual Machine Manager** yang dibuka dari daftar aplikasi. Tutup semua jendelanya. Di Terminal, `pgrep -af virt-manager` harus tidak menampilkan apa pun; perintah ini hanya mencari program virt-manager yang sedang berjalan. Kalau masih ada, keluar dari Fedora (**Log Out**), lalu masuk lagi. Log Out juga menutup VS Code dan sesi Claude. Setelah masuk lagi, buka VS Code dan lanjutkan percakapan dari panel Claude (atau jalankan `claude --continue` di Terminal dari folder `~/blueVM`), lalu minta Claude membuka blueVM lagi.

### Muncul permintaan password yang tidak kamu duga

Jendela **Authentication Required** berarti ada program yang meminta hak administrator, misalnya untuk tersambung ke sistem virtualisasi Fedora yang asli. Kalau Claude tidak memberitahumu sebelumnya, klik **Cancel** dan tanyakan dulu untuk apa. Password tetap hanya diketik di layar login Fedora, di Terminal, atau di jendela seperti itu, tidak pernah di chat.

### libvirt menyuruh melepas GPU secara manual

Pesan seperti `Unmanaged PCI device ... must be manually detached from the host` berarti VM menolak menyala karena RTX 3070 Ti belum dipegang vfio-pci. Penolakan itu memang pengaman blueVM. **Jangan pernah menjalankan `virsh nodedev-detach`**, juga kalau internet menyarankannya: selama desktop menyala, melepas kartu dengan cara itu bisa membuat layar membeku atau Fedora crash. Berhenti dan tanyakan Claude.

## 7. Sumber

Dicek 21 Desember 2026. Nama menu dan tulisan di layar bisa berubah di versi yang lebih baru.

**Dokumen dan file di repo ini**

- [PROGRESS.md](PROGRESS.md), [PANDUAN-DUALBOOT.md](PANDUAN-DUALBOOT.md), [ARSITEKTUR.md](ARSITEKTUR.md#aturan-modifikasi-kode), [rancangan Fase 4](rancangan/FASE4-BLUEVM-HOST.md) (bagian 12.1, 12.6, 13, 14, 16, 17, 19.6), [rancangan wizard](rancangan/FASE3-WIZARD.md) (bagian 7 dan 11)
- [README.md](../README.md), [CONTRIBUTING.md](../CONTRIBUTING.md), [virt-manager.spec.in](../virt-manager.spec.in), [.pre-commit-config.yaml](../.pre-commit-config.yaml), [.gitignore](../.gitignore), [virtinst/bluevm/meson.build](../virtinst/bluevm/meson.build)
- Tes: [tests/conftest.py](../tests/conftest.py), [tests/__init__.py](../tests/__init__.py), [tests/meson.build](../tests/meson.build), [tests/test_dist.py](../tests/test_dist.py), [tests/magicuri.py](../tests/magicuri.py), [tests/test_bluevm_ui.py](../tests/test_bluevm_ui.py), [tests/test_bluevm_hostrun.py](../tests/test_bluevm_hostrun.py)
- Workflow GitHub: [ci.yml](../.github/workflows/ci.yml), [pre-commit.yml](../.github/workflows/pre-commit.yml), [codespell.yml](../.github/workflows/codespell.yml)
- Kode: [virtinst/xmlapi.py](../virtinst/xmlapi.py), [virtManager/engine.py](../virtManager/engine.py), [virtManager/virtmanager.py](../virtManager/virtmanager.py), [virtManager/lib/testmock.py](../virtManager/lib/testmock.py), [virtManager/bluevm/menu.py](../virtManager/bluevm/menu.py), [virt-manager](../virt-manager), [bluevm-host](../bluevm-host), [virtinst/bluevm/hostcli.py](../virtinst/bluevm/hostcli.py)

**Fedora**

- Daftar paket Fedora 45: https://dl.fedoraproject.org/pub/fedora/linux/releases/45/Everything/x86_64/os/Packages/ dan metadata paket di https://mdapi.fedoraproject.org/
- Spec virt-manager dan libvirt Fedora (branch f45): https://src.fedoraproject.org/rpms/virt-manager dan https://src.fedoraproject.org/rpms/libvirt
- Paket firmware Linux di Fedora (termasuk `nvidia-gpu-firmware`): https://src.fedoraproject.org/rpms/linux-firmware
- Python 3.15 di Fedora: https://fedoraproject.org/wiki/Changes/Python3.15
- Daemon modular libvirt: https://fedoraproject.org/wiki/Changes/LibvirtModularDaemons
- Memasang virtualisasi (Fedora Server, F43–F45): https://docs.fedoraproject.org/en-US/fedora-server/virtualization/installation/
- Halaman lama yang tidak dipakai: https://docs.fedoraproject.org/en-US/quick-docs/virtualization-getting-started/
- Grup paket Workstation dan virtualization (comps, kiwi): https://forge.fedoraproject.org/releng/fedora-comps dan https://forge.fedoraproject.org/releng/kiwi-descriptions
- `~/.bashrc` bawaan Fedora: https://src.fedoraproject.org/rpms/bash/blob/f45/f/dot-bashrc
- dnf5: https://dnf5.readthedocs.io/en/latest/dnf5_plugins/builddep.8.html, https://dnf5.readthedocs.io/en/latest/commands/group.8.html, https://dnf5.readthedocs.io/en/latest/commands/history.8.html, https://dnf5.readthedocs.io/en/latest/dnf5.conf.5.html (`install_weak_deps`)
- Aturan nilai Version di spec RPM: https://rpm.org/docs/latest/manual/spec.html
- Paket git, gh, dan udisks2: https://packages.fedoraproject.org/pkgs/git/git/, https://packages.fedoraproject.org/pkgs/gh/gh/, https://packages.fedoraproject.org/pkgs/udisks2/udisks2/
- sudo dan penyimpanan izinnya per terminal (`timestamp_type`): https://www.sudo.ws/docs/man/sudoers.man/
- Driver virtio untuk Windows: https://docs.fedoraproject.org/en-US/quick-docs/creating-windows-virtual-machines-using-virtio-drivers/ dan https://github.com/virtio-win/virtio-win-pkg-scripts/blob/master/README.md
- Tangkapan layar di GNOME (**Shift+Print**, folder Pictures/Screenshots): https://help.gnome.org/users/gnome-help/stable/screen-shot-record.html.en

**libvirt**

- Driver QEMU (koneksi system dan session): https://libvirt.org/drvqemu.html
- polkit di libvirt (`org.libvirt.unix.manage` dan `org.libvirt.unix.monitor`): https://libvirt.org/auth.html dan https://libvirt.org/aclpolkit.html
- Perintah `virsh`, termasuk koneksi read-only `-r`: https://libvirt.org/manpages/virsh.html
- Grup libvirt setara root: https://bugzilla.redhat.com/show_bug.cgi?id=1284447

**VS Code**

- Memasang VS Code di Linux: https://code.visualstudio.com/docs/setup/linux
- Perintah `code`: https://code.visualstudio.com/docs/configure/command-line
- Versi Flathub yang tidak resmi: https://github.com/flathub/com.visualstudio.code

**Claude Code**

- Pemasangan dan cara menghapusnya: https://code.claude.com/docs/en/setup dan https://code.claude.com/docs/en/troubleshoot-install
- Login: https://code.claude.com/docs/en/authentication
- Ekstensi VS Code: https://code.claude.com/docs/en/vs-code dan https://code.claude.com/docs/en/vs-code-settings
- Aplikasi desktop di Linux: https://code.claude.com/docs/en/desktop-linux
- Memori dan lokasi data proyek: https://code.claude.com/docs/en/memory dan https://code.claude.com/docs/en/sessions

**git dan GitHub**

- Memasang git: https://git-scm.com/install/linux
- `git clone`, `git bundle`, `git add`, dan pengaturan `core.*`: https://git-scm.com/docs/git-clone, https://git-scm.com/docs/git-bundle, https://github.com/git/git/blob/master/Documentation/git-add.adoc, https://github.com/git/git/blob/master/Documentation/config/core.adoc
- Nama dan email commit: https://docs.github.com/en/get-started/git-basics/setting-your-username-in-git dan https://docs.github.com/en/account-and-profile/how-tos/email-preferences/setting-your-commit-email-address
- Bentuk email noreply: https://docs.github.com/en/account-and-profile/reference/email-addresses-reference
- Memblokir push yang membuka email pribadi: https://docs.github.com/en/account-and-profile/how-tos/email-preferences/blocking-command-line-pushes-that-expose-your-personal-email-address
- Login HTTPS dan penyimpanan kredensial: https://docs.github.com/en/get-started/git-basics/about-remote-repositories dan https://docs.github.com/en/get-started/git-basics/caching-your-github-credentials-in-git
- Git Credential Manager (jendela login GitHub di Windows): https://github.com/git-ecosystem/git-credential-manager
- Izin `workflow` untuk file `.github/workflows`: https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps
- Pembatasan akses aplikasi OAuth di organisasi (Grant dan Request): https://docs.github.com/en/organizations/managing-oauth-access-to-your-organizations-data/about-oauth-app-access-restrictions
- GitHub CLI: https://github.com/cli/cli/blob/trunk/docs/install_linux.md, https://cli.github.com/manual/gh_auth_login (opsi `-s`, dan login yang kedaluwarsa lalu diperbarui otomatis), https://cli.github.com/manual/gh_auth_refresh, https://cli.github.com/manual/gh_auth_status, https://cli.github.com/manual/gh_auth_setup-git
- Login gh yang kedaluwarsa menjadi bawaan sejak gh 2.108.0: https://github.com/cli/cli/releases/tag/v2.108.0, dan versi gh di Fedora 45: https://mdapi.fedoraproject.org/f45-updates/pkg/gh
- CI upstream di Fedora: https://github.com/virt-manager/virt-manager/actions/workflows/ci.yml

**Windows**

- Jendela **Replace or Skip Files** saat menyalin di File Explorer: https://devblogs.microsoft.com/oldnewthing/20190604-00/?p=102539

**Partisi Windows dan hard disk di Fedora**

- Files (Nautilus) tanpa "Other Locations": https://gitlab.gnome.org/GNOME/nautilus/-/raw/main/NEWS
- Opsi mount udisks dan perintah `udisksctl`: https://storaged.org/doc/udisks2-api/latest/mount_options.html dan https://manpages.debian.org/testing/udisks2/udisksctl.1.en.html
- Driver ntfs3 (penolakan volume "dirty" dan penulisan saat read-write): kode sumber kernel Linux, https://github.com/torvalds/linux/tree/master/fs/ntfs3
- Menyalin dan melepas disk di GNOME: https://help.gnome.org/users/gnome-help/stable/files-copy.html.en dan https://help.gnome.org/users/gnome-help/stable/files-removedrive.html.en
- Laporan bug Fedora tentang Windows yang di-hibernate dan NTFS: https://bugzilla.redhat.com/show_bug.cgi?id=1988745 dan https://bugzilla.redhat.com/show_bug.cgi?id=2208168

**Python dan alat lint**

- black 25.1.0 dan ruff 0.12.0: https://pypi.org/project/black/25.1.0/ dan https://pypi.org/project/ruff/0.12.0/
- `subprocess` di CPython 3.15: https://github.com/python/cpython/blob/3.15/Lib/subprocess.py
