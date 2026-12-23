# Panduan Dual Boot: Windows + Fedora untuk blueVM

Panduan ini untuk pemilik PC blueVM dan ditulis untuk orang awam. Isinya langkah demi langkah memasang Fedora (Linux) di samping Windows, mulai dari backup dan membuat flashdisk Fedora sampai Fedora siap dipakai untuk blueVM.

| | |
|---|---|
| PC | ASRock B550 Pro4 (BIOS P4.00), Ryzen 5 5500GT, RTX 3070 Ti, RAM 2×16 GB, satu SSD NVMe 512 GB |
| Windows sekarang | Windows 10 Pro di SSD yang memakai mode AMD RAID |
| Disusun | 20 Desember 2026, dari riset web, lalu direview. Sumbernya ada di bagian [Sumber](#sumber) |
| Status | Belum pernah dicoba di PC ini. Tulisan di layar bisa sedikit berbeda dari panduan |

> **Sebelum mulai**
>
> - Baca seluruh panduan ini sekali sampai habis.
> - **Buka panduan ini di HP.** PC akan restart berkali-kali dan tidak bisa menampilkan panduan selama proses. Claude menyediakan versi HP berupa halaman di claude.ai. Buka tautannya di HP dengan akun Claude yang sama, lalu pastikan tabel-tabelnya terbaca. Halaman itu tidak bergantung pada PC, jadi tetap bisa dibuka walaupun isi SSD dihapus di Jalur B.
> - **Cara bertanya ke Claude.** Selama Windows di PC ini masih menyala, tanyakan ke Claude di PC. Kalau PC sedang di BIOS, di Fedora dari flashdisk, atau Windows sudah dipasang ulang, pakai aplikasi Claude di HP. Mulai chat baru dan lampirkan file panduan ini supaya Claude tahu konteksnya. Karena itu, kirim file `docs/PANDUAN-DUALBOOT.md` ke HP-mu sebelum mulai, misalnya lewat e-mail ke diri sendiri.
> - Setiap kali bertanya, tulis tahap dan nomor langkahnya, Jalur A atau B, apa yang sudah kamu lakukan, dan apa yang terlihat di layar, beserta fotonya. Tunggu jawabannya sebelum mengubah apa pun.
> - Kalau ragu atau layar tidak sesuai panduan, berhenti dan tanyakan dulu. Jangan menebak.

## Ringkasan paling penting

- **Ya, kamu akan memakai dual boot.** Windows tetap ada, dan Fedora dipasang di sebelahnya.
- **SSD-mu sekarang memakai mode AMD RAID.** Selama mode itu aktif, Fedora tidak boleh dipasang ke SSD karena bisa merusak data.
- **Ada dua kemungkinan jalur.** Jalur A: Windows bisa dipindah ke mode biasa tanpa instal ulang. Jalur B: Windows harus dipasang ulang. Petunjuk dari Windows mengarah ke **Jalur B**, tapi [Tahap 2](#tahap-2-cek-jenis-disk-read-only) memastikannya dalam 15 menit tanpa mengubah apa pun.
- **Backup dulu**, apa pun jalurnya.

## Daftar isi

1. [Jadi, saya pakai dual boot?](#1-jadi-saya-pakai-dual-boot)
2. [Masalah utama: SSD dalam mode AMD RAID](#2-masalah-utama-ssd-dalam-mode-amd-raid)
3. [Peta langkah](#3-peta-langkah)
4. [Yang perlu disiapkan](#4-yang-perlu-disiapkan)
5. [Istilah yang akan sering muncul](#5-istilah-yang-akan-sering-muncul)
6. [Tahap 1: Persiapan](#tahap-1-persiapan)
7. [Tahap 2: Cek jenis disk (read-only)](#tahap-2-cek-jenis-disk-read-only)
8. [Tahap 3: Pindahkan Windows ke mode biasa (Jalur A)](#tahap-3-pindahkan-windows-ke-mode-biasa-jalur-a)
9. [Tahap 4: Pasang CPU dan GPU baru](#tahap-4-pasang-cpu-dan-gpu-baru)
10. [Tahap 5: Pengaturan BIOS untuk blueVM](#tahap-5-pengaturan-bios-untuk-bluevm)
11. [Tahap 6A: Siapkan ruang untuk Fedora (Jalur A)](#tahap-6a-siapkan-ruang-untuk-fedora-jalur-a)
12. [Tahap 6B: Pasang ulang Windows 11 (Jalur B)](#tahap-6b-pasang-ulang-windows-11-jalur-b)
13. [Tahap 7: Coba Fedora dari flashdisk](#tahap-7-coba-fedora-dari-flashdisk)
14. [Tahap 8: Pasang Fedora](#tahap-8-pasang-fedora)
15. [Tahap 9: Setelah Fedora terpasang](#tahap-9-setelah-fedora-terpasang)
16. [Kalau ada masalah](#kalau-ada-masalah)
17. [Jangan lakukan ini](#jangan-lakukan-ini)
18. [Checklist ringkas](#checklist-ringkas)
19. [Sumber](#sumber)

## 1. Jadi, saya pakai dual boot?

**Ya.** Dual boot artinya satu PC punya dua sistem operasi. Setiap kali PC menyala, kamu memilih mau masuk **Windows** atau **Fedora**. Hanya satu yang berjalan dalam satu waktu, seperti rumah dengan dua kamar: kamu hanya bisa berada di salah satu kamar.

Kenapa harus begitu:

- blueVM menyerahkan RTX 3070 Ti ke "komputer virtual" (VM) berisi Windows 11. Untuk itu, Linux harus memegang hardware PC secara langsung.
- WSL yang dipakai untuk tes selama ini adalah Linux yang menumpang di dalam Windows. WSL tidak bisa menyerahkan GPU ke VM.
- Windows asli tetap ada. Fedora hanya ditambahkan di sebelahnya.

Gambaran akhirnya:

1. Nyalakan PC, lalu pilih **Fedora** di menu awal.
2. Fedora memakai grafis bawaan Ryzen 5 5500GT untuk menampilkan desktop.
3. Buka blueVM. Windows 11 berjalan di dalam VM dengan RTX 3070 Ti.
4. Windows asli tetap bisa dipilih di menu awal kapan saja.

Windows asli juga berguna untuk hal yang memang menolak berjalan di VM. Contohnya sebagian game dengan anti-cheat. Untuk game seperti itu, jalan yang sah adalah memainkannya di Windows asli lewat dual boot.

## 2. Masalah utama: SSD dalam mode AMD RAID

Windows di PC ini dipasang saat BIOS memakai **mode AMD RAID**. Di mode itu, SSD dibaca lewat driver RAID khusus AMD. Linux tidak memakai driver itu: Linux membaca SSD "mentah", melewati lapisan RAID.

Bayangkan SSD sebagai buku:

- **Disk legacy:** isi Windows mulai di halaman 1, seperti buku biasa. Lapisan RAID hanya membungkus dari luar.
- **Disk array:** lapisan RAID menambahkan halaman miliknya sendiri di bagian depan, jadi isi Windows mulai di halaman yang lebih jauh. Mode biasa dan Linux membaca dari halaman 1, jadi mereka tidak menemukan Windows di tempat yang diharapkan.

Akibatnya:

| | Jalur A: disk legacy | Jalur B: disk array |
|---|---|---|
| Windows bisa dipindah ke mode biasa tanpa instal ulang? | Bisa, dengan trik Safe Mode yang didokumentasikan Microsoft | Tidak bisa |
| Yang dilakukan | [Tahap 3](#tahap-3-pindahkan-windows-ke-mode-biasa-jalur-a), lalu [Tahap 6A](#tahap-6a-siapkan-ruang-untuk-fedora-jalur-a) | Backup, lalu [pasang ulang Windows 11](#tahap-6b-pasang-ulang-windows-11-jalur-b) dengan mode RAID mati |
| Data pribadi | Tetap di tempat | Dipulihkan dari backup |

**Petunjuk dari Windows mengarah ke Jalur B.** Windows melihat disk "AMD-RAID Array 1" sebesar 511.493.275.648 byte. SSD 512 GB standar berukuran 512.110.190.592 byte. Selisih sekitar 588 MB itu cocok dengan ruang yang dipakai lapisan RAID untuk catatannya sendiri. Ini baru petunjuk, belum pasti. [Tahap 2](#tahap-2-cek-jenis-disk-read-only) memastikannya.

Kalau ternyata Jalur B, kerugiannya kecil:

- Windows 10 di PC ini baru dipasang pada 12 Desember 2026, dan folder pengguna sekitar 51 GB. Backup-nya ringan.
- Windows 10 di PC ini tidak lagi menerima update keamanan bulanan. Build-nya masih 19045.6466, dan Windows 10 hanya mendapat update keamanan lewat program ESU dari Microsoft. Memasang Windows 11 yang masih didukung memang langkah yang masuk akal.

Yang **tidak** boleh dilakukan selama mode RAID masih aktif: memasang Fedora ke SSD, atau memakai driver RAID AMD untuk Linux (`rcraid`). Driver itu tidak resmi untuk B550, tidak stabil, dan tidak didukung AMD di Linux.

## 3. Peta langkah

| Tahap | Isi | Hardware | Perkiraan waktu | Jalur |
|---|---|---|---|---|
| 1 | Persiapan: backup, password, flashdisk Fedora, foto BIOS | Lama | 1–3 jam | Semua |
| 2 | Cek jenis disk dari Fedora Live, tanpa mengubah apa pun | Lama | 15 menit | Semua |
| 3 | Pindahkan Windows ke mode biasa | Lama | 30 menit | A saja |
| 4 | Pasang CPU dan GPU baru | Diganti | 1 jam | Semua |
| 5 | Pengaturan BIOS untuk blueVM | Baru | 15 menit | Semua |
| 6A | Kecilkan partisi Windows untuk Fedora | Baru | 30 menit | A |
| 6B | Pasang ulang Windows 11 dengan mode RAID mati. Flashdisk Windows 11 (6B.1) dibuat lebih dulu, dengan hardware lama | Baru (6B.1: lama) | 2–4 jam | B |
| 7 | Coba Fedora dari flashdisk dan cek kesiapan blueVM | Baru | 20 menit | Semua |
| 8 | Pasang Fedora | Baru | 30–45 menit | Semua |
| 9 | Setelah Fedora terpasang | Baru | 30–60 menit | Semua |

Semua tahap boleh dikerjakan dalam satu hari atau dibagi ke beberapa hari, asalkan urutannya sama.

Kenapa urutannya begini:

- **Cek dulu, ubah belakangan.** Tahap 2 hanya melihat. Keputusan Jalur A atau B diambil dari hasilnya.
- **Jalur A selesai sebelum ganti CPU.** Kalau pengaturan BIOS kembali ke default saat ganti CPU, mode RAID ikut mati. Windows yang masih bergantung pada mode RAID lalu gagal menyala. Setelah Tahap 3, Windows sudah memakai mode biasa yang sama dengan default BIOS, jadi reset BIOS tidak lagi berbahaya.
- **Jalur B dikerjakan setelah ganti CPU,** supaya Windows 11 langsung dipasang di hardware barunya. Flashdisk Windows 11 dibuat sebelum ganti hardware, selagi Windows 10 masih dipakai.
- **Satu perubahan besar dalam satu waktu,** supaya penyebab masalah mudah ditemukan.

## 4. Yang perlu disiapkan

- [ ] **Flashdisk kedua, khusus untuk Fedora**, minimal 4 GB. Seluruh isinya akan terhapus. Di PC ini hanya terlihat satu flashdisk, yaitu ESD-USB. Kalau kamu tidak punya flashdisk lain, beli satu lagi sebelum mulai.
- [ ] **ESD-USB jangan dipakai untuk Fedora.** Jalur A: simpan apa adanya, karena installer Windows di dalamnya adalah alat penyelamat kalau Windows bermasalah di Tahap 3. Jalur B: ESD-USB dipakai untuk installer Windows 11 di 6B.1 (butuh minimal 8 GB, isinya akan ditimpa). Jadi Jalur B memakai kedua flashdisk: flashdisk Windows 11 dulu, lalu flashdisk Fedora.
- [ ] **Hard disk eksternal minimal 64 GB** untuk backup, atau penyimpanan cloud berbayar dengan ruang sebesar itu. OneDrive gratis hanya 5 GB, dan mengunggah 51 GB bisa makan waktu berjam-jam. Jangan menyimpan backup di flashdisk Fedora atau ESD-USB. Jalur B menghapus seluruh SSD, jadi backup harus lengkap.
- [ ] **Password akun Windows** (bukan hanya PIN). Password ini cadangan untuk masuk Safe Mode di Tahap 3 kalau PIN tidak bisa dipakai, dan setelah ganti CPU PIN lama tidak berlaku lagi. Kalau akunmu akun Microsoft, ini password akun Microsoft.
- [ ] **Jalur B saja: kabel LAN** dari router ke PC. Windows 11 wajib tersambung ke internet dan memakai akun Microsoft saat pertama kali disiapkan.
- [ ] **HP** untuk membaca panduan ini dan memotret layar.
- [ ] **Internet** untuk mengunduh Fedora (sekitar 2,9 GB), driver, dan untuk Jalur B, Windows 11.
- [ ] **Pasta termal**, **alkohol isopropil**, dan tisu yang tidak berbulu, untuk Tahap 4. Tidak perlu kalau kamu memakai kipas bawaan kotak Ryzen 5 5500GT (Wraith Stealth), karena pastanya sudah terpasang di bawah kipas itu.
- [ ] **Kabel HDMI** dari motherboard ke monitor. Motherboard ini hanya punya port HDMI dan VGA, tanpa DisplayPort. Cek kabel monitormu sekarang. Kalau colokannya DisplayPort, siapkan kabel HDMI.
- [ ] **Obeng plus (+)** untuk casing, kipas CPU, dan sekrup kartu grafis.
- [ ] **PSU minimal 750 W**, sesuai saran NVIDIA untuk RTX 3070 Ti. Baca label di samping PSU saat PC mati dan kabel listriknya dicabut. Kalau di bawah 750 W, foto labelnya dan kabari Claude sebelum memasang RTX 3070 Ti.
- [ ] **Waktu tenang.** Jangan dikerjakan terburu-buru atau saat listrik sering padam.

Kalau belum punya flashdisk kedua, kerjakan dulu 1.1, 1.2, 1.3, dan 1.5. Jangan menulis apa pun ke ESD-USB, lalu kabari Claude.

Yang sudah dicek di PC ini pada 20 Desember 2026, jadi tidak perlu diurus:

- **BitLocker mati.** Tidak perlu kunci pemulihan BitLocker.
- **Fast Startup mati.** Windows benar-benar mati saat Shut down.

## 5. Istilah yang akan sering muncul

| Istilah | Artinya |
|---|---|
| **BIOS** (atau UEFI) | Menu pengaturan motherboard yang muncul sebelum Windows. Masuk dengan menekan **Del** atau **F2** berulang kali sesaat setelah PC dinyalakan |
| **Boot menu** | Daftar "mau menyala dari mana": SSD atau flashdisk. Muncul dengan menekan **F11** berulang kali sesaat setelah PC dinyalakan |
| **Partisi** | Sekat di dalam SSD. Windows ada di partisi C:. Fedora butuh sekat sendiri |
| **Mode AMD RAID** | Cara motherboard menyajikan SSD lewat driver RAID khusus AMD. Fedora butuh mode biasa (NVMe/AHCI) |
| **Secure Boot** | Pengaman yang hanya mengizinkan sistem operasi bertanda tangan resmi untuk menyala. Fedora 45 didukung, jadi biarkan tetap aktif |
| **Live USB** | Fedora yang berjalan dari flashdisk tanpa memasang apa pun ke SSD. Dipakai untuk mencoba dan mengecek |
| **GRUB** | Menu pilihan Fedora atau Windows yang muncul setiap kali PC menyala setelah Fedora terpasang |
| **iGPU** | Grafis bawaan di dalam Ryzen 5 5500GT. Fedora memakai ini untuk layar |
| **Terminal** | Jendela untuk mengetik perintah di Fedora. Karena panduan ini dibuka di HP, perintahnya kamu ketik sendiri di PC, persis sama: huruf, spasi, dan tanda baca |

## Tahap 1: Persiapan

Dikerjakan sebelum hardware diganti.

### 1.1 Backup data penting

Jalur A mengubah cara SSD dibaca dan ukuran partisi Windows. Jalur B menghapus seluruh isi SSD. Jadi backup wajib.

1. Colok hard disk eksternal, atau siapkan penyimpanan cloud. Folder pengguna di PC ini sekitar 51 GB, jadi siapkan ruang minimal 64 GB. Menyalin 51 GB ke hard disk USB 3 kira-kira 15–30 menit.
   - Kalau memakai hard disk atau flashdisk, cek dulu jenisnya: di **This PC**, klik kanan drive itu, lalu pilih **Properties**. **File system** harus `NTFS` atau `exFAT`. Kalau tertulis `FAT32`, jangan pakai drive itu dan kabari Claude, karena file di atas 4 GB tidak bisa disalin ke sana.
   - Kalau memakai cloud, ingat bahwa ruang gratis biasanya hanya 5–15 GB, jadi pastikan ruang kosongnya memang minimal 64 GB.
2. Salin folder ini: **Desktop, Documents, Downloads, Pictures, Music, Videos, Saved Games** (semuanya ada di `C:\Users\<nama akunmu>`), dan folder lain yang kamu buat sendiri, misalnya `C:\Proyek`.
   - Kalau saat menyalin muncul jendela error apa pun (misalnya **File Too Large**, **File In Use**, atau **Destination Path Too Long**), **jangan klik Skip**. Klik **Cancel**, foto pesannya, lalu kabari Claude.
   - Salin juga folder **.claude** di folder pengguna. Caranya: buka File Explorer, ketik `%USERPROFILE%` di kolom alamat, tekan **Enter**, lalu salin folder `.claude`. Isinya catatan dan riwayat Claude untuk proyek blueVM.
   - Kalau kamu menyimpan file sendiri di dalam WSL Ubuntu, salin juga. Caranya: ketik `\\wsl$` di kolom alamat File Explorer, tekan **Enter**, buka folder Ubuntu, lalu salin file milikmu dari folder `home`.
   - Game dari Steam, Epic, dan toko sejenis tidak perlu di-backup karena bisa diunduh ulang. Pastikan saja save game-nya tersinkron ke cloud.
3. Jangan lupa data yang sering terlewat:
   - Save game yang tidak tersinkron ke cloud. Kalau tidak tahu di mana save game-mu disimpan, kabari Claude dengan nama game-nya.
   - Password dan bookmark browser. Cara termudah: aktifkan sinkronisasi akun browser.
   - Kunci lisensi aplikasi berbayar, dan installer aplikasi yang tidak bisa diunduh ulang.
4. Foto daftar aplikasi terpasang (**Settings > Apps > Apps & features**) supaya mudah memasang ulang.
5. Pastikan backup lengkap. Jalur B menghapus seluruh SSD, jadi file yang terlewat hilang selamanya.
   - Klik kanan setiap folder asli, pilih **Properties**, lalu bandingkan **Size** dan **Contains** (jumlah file dan folder) dengan folder yang sama di backup. Angkanya harus sama atau hampir sama. Kalau selisihnya besar, kabari Claude.
   - Kalau memakai cloud: buka situs cloud-nya di HP. Semua folder harus ada, dan tidak boleh ada peringatan penyimpanan penuh.
   - Terakhir, buka beberapa file terpenting dari backup.
6. Pastikan folder **blueVM** di dalam **Documents** ikut tersalin utuh dan isinya bisa dibuka. Salin foldernya sekaligus, jangan isinya satu per satu, supaya folder tersembunyi `.git` di dalamnya ikut tersalin. Setelah Fedora terpasang, folder ini dipindahkan ke Fedora. Sebelum Windows 10 berhenti dipakai, kerjakan juga [bagian 2 panduan pindah ke Fedora](PINDAH-KE-FEDORA.md#2-sebelum-meninggalkan-windows): push ke GitHub (kalau sudah bisa), folder `blueVM-terbaru` di backup, menghapus file login Claude dari backup, dan menyimpan panduan itu serta laporan akhir Claude di HP. Batasnya: sebelum [6B.2](#6b2-matikan-mode-raid) langkah 3 di Jalur B, atau sebelum [Tahap 7](#tahap-7-coba-fedora-dari-flashdisk) di Jalur A.

Simpan backup ini sampai Fedora dan Windows berjalan baik selama beberapa minggu.

### 1.2 Cek aktivasi Windows

Aktivasi Windows terikat pada hardware PC. Kalau lisensinya juga terhubung ke akun Microsoft, aktivasi lebih mudah dipulihkan setelah hardware diganti atau Windows dipasang ulang.

1. Buka **Settings > Update & Security > Activation**.
2. Baca tulisan di samping **Activation**:
   - `Windows is activated with a digital license linked to your Microsoft account`: sudah ideal.
   - `Windows is activated with a digital license` saja:
     1. Buka dulu **Settings > Accounts > Your info**.
     2. Kalau di bawah namamu ada alamat e-mail, kembali ke **Activation**, klik **Add an account**, lalu masuk dengan akun Microsoft-mu. Langkah ini dianjurkan Microsoft sebelum mengganti hardware.
     3. Buka lagi halaman **Activation**. Tulisannya harus berubah menjadi `Windows is activated with a digital license linked to your Microsoft account`.

     Kalau di **Your info** tertulis **Local Account**, foto halaman itu dan tanyakan ke Claude dulu.
   - Tulisan lain, misalnya `Windows is activated with a product key` atau `Windows is not activated`: foto dan tanyakan ke Claude dulu.
3. Foto halaman ini dengan HP.

### 1.3 Pastikan bisa masuk Windows dengan password tanpa internet

Setelah ganti CPU, PIN Windows Hello biasanya harus dibuat ulang, jadi kamu perlu masuk dengan password. Di Safe Mode pada Tahap 3 (Jalur A), wajah dan sidik jari tidak bisa dipakai. PIN biasanya masih bisa, tapi kalau PIN gagal, password adalah satu-satunya cadangan. Safe Mode juga tidak tersambung ke internet, jadi Windows hanya menerima password terakhir yang dipakai di PC ini.

Uji ini dikerjakan setelah 1.2, karena **Add an account** di 1.2 bisa mengubah password untuk masuk Windows menjadi password akun Microsoft-mu.

1. Putuskan internet: cabut kabel LAN, atau matikan **Wi-Fi** lewat ikon jaringan di pojok kanan bawah.
2. Kunci layar dengan **Windows + L**.
3. Klik **Sign-in options**, pilih ikon kunci (password), lalu masuk dengan password.
4. Sambungkan lagi internetnya.

Kalau berhasil, kamu siap. Kalau gagal, sambungkan lagi internet dan masuk seperti biasa (misalnya dengan PIN), lalu cari penyebabnya:

- Tidak ada ikon kunci (password): buka **Settings > Accounts > Sign-in options**, matikan **Require Windows Hello sign-in for Microsoft accounts**, lalu ulangi uji.
- Muncul `Your device is offline. Please sign in with the last password used on this device`: Windows masih menyimpan password lama. Selagi internet tersambung, kunci layar dan masuk sekali dengan password yang benar, lalu ulangi uji.
- Akun Microsoft-mu tidak punya password (selama ini masuk hanya lewat aplikasi Authenticator atau kode): di HP, buka https://account.live.com/proofs/manage/additional. Di bagian **Passwordless account**, pilih **Turn off**, lalu **Next**, dan ikuti petunjuk membuat password.
- Lupa password: reset di account.microsoft.com.

Setelah membuat atau mengganti password, masuk ke Windows sekali dengan password itu **selagi internet tersambung**, lalu ulangi uji tanpa internet. Kalau tetap gagal, kabari Claude. **Jangan mulai Tahap 3 sebelum uji ini berhasil.**

### 1.4 Buat flashdisk Fedora

Fedora dibuat dengan **Fedora Media Writer**, aplikasi resmi dari Fedora. Aplikasi ini mengunduh Fedora sekaligus menulisnya ke flashdisk.

Pakai **Fedora 45** (rilis 3 November 2026) atau yang lebih baru. Versi ini sudah membawa tanda tangan Secure Boot dari sertifikat Microsoft lama dan baru, jadi bisa menyala dengan Secure Boot aktif. Jangan memakai flashdisk Fedora versi lama.

1. Di Windows, buka https://fedoraproject.org/workstation/download.
2. Unduh **Fedora Media Writer** versi Windows (file `FedoraMediaWriter-win64-5.3.2.exe`, sekitar 29 MB), lalu pasang seperti aplikasi biasa.
3. **Cabut semua flashdisk dan hard disk eksternal lain**, termasuk ESD-USB dan hard disk backup. Colok hanya flashdisk untuk Fedora. Ini supaya tidak salah pilih. Flashdisk Fedora adalah flashdisk kedua itu, bukan ESD-USB.
4. Buka **Fedora Media Writer**. Di layar **Select Image Source**, pilih **Download automatically**, lalu klik **Next**.
5. Di layar **Select Fedora Release**, pilih **Official Editions**, pilih **Fedora Workstation**, lalu klik **Next**.
6. Di layar **Write Options**, cek tiga isian:
   - **Version**: `45`, atau angka yang lebih besar asalkan tidak bertuliskan Beta.
   - **Hardware Architecture**: Intel/AMD 64-bit (x86_64).
   - **USB Drive**: nama dan ukuran flashdisk Fedora-mu.
7. Klik **Download & Write**. Muncul peringatan bahwa seluruh isi flashdisk akan dihapus (`The entire device ... will be erased`). Ukuran yang disebut bisa sedikit lebih kecil dari angka di label flashdisk, misalnya 28,9 GB untuk flashdisk 32 GB. Kalau nama dan ukurannya cocok dengan flashdisk Fedora, klik **Write** (atau **Download & Write**). Kalau ragu, klik **Cancel**.
8. Tunggu, kira-kira 15–45 menit tergantung kecepatan internet dan flashdisk. Aplikasi mengunduh sekitar 2,9 GB (**Downloading**), lalu menulis ke flashdisk (**Writing**). Jangan cabut flashdisk selama proses.
9. Setelah muncul tulisan **Successfully Written**, klik **Finish**.
10. Kalau Windows menampilkan pesan bahwa flashdisk perlu diformat (`You need to format the disk...`), klik **Cancel**. Windows hanya tidak mengenali format Linux. Kalau diformat, isi Fedora di flashdisk terhapus.
11. Cabut flashdisk dan beri label "Fedora".

Kalau lebih suka mengunduh sendiri: file yang benar bernama `Fedora-Workstation-Live-45-1.4.x86_64.iso` (sekitar 2,9 GB). Di Fedora Media Writer, pilih **Select .iso file** di layar pertama. Pastikan nama filenya tidak mengandung kata Beta.

Nanti, kalau flashdisk ingin dipakai biasa lagi: buka Fedora Media Writer dengan flashdisk tercolok, pilih **Restore** (nama flashdisk), klik **Next**, lalu **Restore**.

### 1.5 Foto pengaturan BIOS sekarang

Foto ini jadi catatan kalau nanti ada pengaturan yang berubah sendiri.

> **Cara memakai BIOS ASRock**
>
> - Mulai tekan **Del** berulang kali (sekitar dua kali per detik) begitu layar gelap saat restart. Kalau Windows terlanjur menyala, restart dan coba lagi.
> - Kalau tetap tidak bisa, masuk lewat Windows:
>   1. Buka **Settings > Update & Security > Recovery**. Di Windows 11: **Settings > System > Recovery**.
>   2. Di **Advanced startup**, klik **Restart now**.
>   3. Pilih **Troubleshoot > Advanced options > UEFI Firmware Settings > Restart**.
>
>   Jangan pilih **Reset this PC**.
> - Tanda **>** berarti "lalu buka". Contoh: **Advanced > AMD PBS** artinya klik tab **Advanced** di atas, lalu klik **AMD PBS**.
> - Mouse bisa dipakai. Dengan keyboard: tombol panah untuk berpindah, **Enter** untuk membuka atau memilih, **Esc** untuk kembali.
> - Mengubah nilai: klik nilainya, lalu pilih nilai baru dari daftar yang muncul.
> - Simpan dan keluar: **F10**, lalu **Yes**. Keluar tanpa menyimpan: tab **Exit** > **Discard Changes and Exit** > **Yes**.
> - **Jangan tekan F9.** Tombol itu memuat pengaturan default untuk semua item, termasuk mematikan mode RAID yang masih dipakai Windows-mu. Kalau terlanjur menekan F9, atau muncul pertanyaan yang tidak kamu kenal, pilih **No**.
> - Saat memotret: matikan flash, pegang HP lurus menghadap layar, lalu cek apakah tulisannya terbaca. Kalau halaman tidak muat, gulir dan foto lagi.

1. Restart PC. Begitu layar gelap, tekan **Del** berulang kali (sekitar dua kali per detik) sampai BIOS terbuka. Jangan menunggu logo ASRock muncul.
2. Kalau tampilannya sederhana (EZ Mode), tekan **F6** untuk pindah ke Advanced Mode.
3. Foto halaman-halaman ini dengan HP. **Jangan mengubah apa pun.**
   - **Advanced > Storage Configuration**: bagian **SATA Mode**.
   - **Advanced > AMD PBS**: bagian **NVMe RAID mode**.
   - **Advanced > CPU Configuration**: bagian **SVM Mode** dan **AMD fTPM switch**.
   - Tab **Boot**: bagian **Fast Boot**, **Boot Option #1**, dan **CSM**.
   - Tab **Security**, bagian **Secure Boot**.
   - Tab **OC Tweaker**, bagian **DRAM Configuration**.
4. Keluar tanpa menyimpan: buka tab **Exit**, pilih **Discard Changes and Exit**, lalu **Yes**.

## Tahap 2: Cek jenis disk (read-only)

Tahap ini menentukan Jalur A atau B. Fedora dijalankan dari flashdisk dan hanya **melihat** isi SSD. Tidak ada yang diubah, dan mode RAID dibiarkan seperti sekarang.

Dikerjakan dengan hardware lama. Fedora 45 mendukung RX 7800 XT, jadi layar tetap tampil.

### Menyalakan dari flashdisk

> **Cek Fast Boot dulu.** Lihat foto Tahap 1.5 bagian **Fast Boot**. Kalau tertulis selain `Disabled`, ubah dulu: restart, tekan **Del** untuk masuk BIOS, buka tab **Boot**, ubah **Fast Boot** menjadi `Disabled`, lalu tekan **F10** dan **Yes**. Pengaturan ini tidak menyentuh mode RAID dan aman untuk Windows.

1. Colok flashdisk Fedora ke port USB di **belakang** PC (langsung ke motherboard).
2. Restart PC. Begitu layar gelap, tekan **F11** berulang kali (sekitar dua kali per detik). Jangan menunggu logo ASRock muncul. Kalau daftar boot tidak muncul, lihat [bagian ini](#flashdisk-tidak-muncul-di-boot-menu).
3. Di daftar yang muncul, pilih nama flashdisk yang diawali **UEFI:**, lalu tekan **Enter**.
4. Muncul menu Fedora berlatar hitam. Dengan tombol panah, pilih baris yang diawali **Start Fedora** (bukan yang diawali **Test this media**), lalu tekan **Enter**.
   - Kalau terlambat memilih, Fedora memeriksa flashdisk dulu. Pemeriksaan itu kadang keliru melaporkan flashdisk rusak di 4,8%. Kalau itu terjadi, restart dan pilih **Start Fedora** dengan cepat.
5. Tunggu 1–2 menit sampai desktop Fedora tampil. Muncul jendela **Welcome to Fedora Linux** dengan tombol **Install Fedora Linux…** dan **Not Now**. Klik **Not Now**. Di tahap ini kita hanya melihat, tidak memasang.
   - Kalau yang muncul layar login, tekan **Enter**. Ini masalah yang sudah diketahui di Fedora 45 pada sebagian PC.
   - Kalau layar tetap hitam, tekan dan tahan tombol power sekitar 5 detik sampai PC mati, lalu nyalakan lagi dari flashdisk (langkah 2). Di menu Fedora, buka **Troubleshooting**, lalu pilih mode grafis dasar (basic graphics).

Kalau muncul pesan **Secure Boot Violation** atau **Verification failed**, baca [bagian ini](#secure-boot-violation-saat-menyalakan-flashdisk).

### Perintah pengecekan

Selama di Fedora Live, jangan membuka atau mengklik isi SSD di aplikasi **Files**. Cukup jalankan perintah di bawah, yang hanya membaca.

1. Tekan tombol **Windows** di keyboard (atau klik deretan titik kecil di pojok kiri atas).
2. Ketik `Terminal`, lalu tekan **Enter**. Klik dua kali judul jendela Terminal supaya jendelanya penuh.
3. Ketik perintah ini persis di Terminal, lalu tekan **Enter**:

   ```bash
   sudo fdisk -l /dev/nvme0n1
   ```

   - `-l` adalah tanda minus lalu huruf **l** kecil, bukan angka 1 dan bukan huruf I besar.
   - `nvme0n1` adalah huruf `nvme`, angka nol, huruf `n`, lalu angka satu.
   - Ada satu spasi setelah `sudo`, setelah `fdisk`, dan setelah `-l`.
   - Kalau salah ketik sebelum menekan Enter, hapus dengan **Backspace**. Kalau sudah terlanjur Enter, tekan panah atas untuk memunculkan lagi perintah tadi, perbaiki, lalu tekan Enter.
   - Kalau muncul baris baru yang diawali tanda `>` dan tidak terjadi apa-apa, tekan **Ctrl+C**, lalu ketik ulang.

4. Foto seluruh hasilnya dengan HP, termasuk baris perintah yang kamu ketik, supaya Claude bisa melihat kalau ada salah ketik.

> **Kalau muncul `Welcome to fdisk` atau `Command (m for help):`**, berarti perintahnya salah ketik dan fdisk masuk mode pengeditan. Ketik `q`, tekan **Enter** untuk keluar tanpa mengubah apa pun, lalu ketik ulang perintahnya. **Jangan pernah mengetik `w`.**

### Cara membaca hasilnya

Di bagian paling atas hasil, sebelum baris `Disk /dev/nvme0n1`, kemungkinan muncul dua peringatan berwarna merah: `GPT PMBR size mismatch (...) will be corrected by write.` dan `The backup GPT table is not on the end of the device.` Keduanya wajar di PC ini dan boleh diabaikan. Perintah ini hanya membaca, jadi tidak ada yang ditulis ke SSD.

**Jalur A** kalau semua ini terpenuhi:

- Baris `Units` menyebut `512 bytes`.
- Ada baris `Disklabel type: gpt`.
- Tabel partisi berisi angka **Start** berikut:

| Start | Size | Type |
|---|---|---|
| 2048 | 100M | EFI System |
| 206848 | 16M | Microsoft reserved |
| 239616 | 475.7G | Microsoft basic data |
| 997888000 | 546M | Windows recovery environment |

Di tabel, lihat kolom **Start**, yaitu kolom kedua, tepat setelah nama seperti `/dev/nvme0n1p1`.

**Jalur B** kalau tidak ada baris `Disklabel type` dan tidak ada tabel partisi sama sekali, atau tabelnya berbeda dari tabel di atas.

**Berhenti dan tanyakan Claude** kalau muncul `cannot open /dev/nvme0n1` (cek dulu ejaan perintahnya dan ulangi), atau baris `Units` tidak menyebut `512 bytes`. Ketik juga perintah ini, lalu foto hasilnya:

```bash
lsblk
```

Apa pun hasilnya, kirim foto hasilnya ke Claude untuk dipastikan sebelum lanjut.

### Selesai

1. Klik pojok kanan atas layar, klik ikon power, pilih **Power Off…**, lalu klik **Power Off** di jendela yang muncul.
2. Tunggu sampai PC benar-benar mati (layar gelap dan kipas berhenti), lalu cabut flashdisk. Fedora tidak akan memintanya.
3. Cabut flashdisk, lalu tekan tombol power untuk menyalakan PC. Windows menyala seperti biasa. Tidak ada yang berubah.

Kalau Fedora macet, tekan dan tahan tombol power sekitar 5 detik sampai PC mati. Ini aman selama Fedora berjalan dari flashdisk.

**Kalau hasilnya Jalur B**, baca lagi tiga syarat di awal [Tahap 6B](#tahap-6b-pasang-ulang-windows-11-jalur-b), lalu buat flashdisk Windows 11 ([6B.1](#6b1-buat-flashdisk-windows-11-sebelum-ganti-hardware)) sekarang, sebelum ganti hardware, selagi Windows 10 masih dipakai. Kalau ada syarat yang belum terpenuhi, kabari Claude sebelum mengganti hardware.

## Tahap 3: Pindahkan Windows ke mode biasa (Jalur A)

**Hanya untuk Jalur A.** Kalau hasil Tahap 2 adalah Jalur B, lewati tahap ini.

Windows hanya mau menyala dengan driver penyimpanan yang dipakai saat dipasang. Kalau mode BIOS diganti begitu saja, Windows berhenti dengan layar biru `INACCESSIBLE_BOOT_DEVICE`. Triknya, yang juga didokumentasikan Microsoft: suruh Windows menyala sekali dalam **Safe Mode**. Di Safe Mode, Windows memuat driver penyimpanan standar dan menyesuaikan diri.

> **Pegangan:** mengganti mode di BIOS tidak menulis apa pun ke SSD. Kalau Windows gagal menyala setelah mode diganti, kembalikan pengaturan seperti di foto Tahap 1, dan semuanya kembali seperti semula. Syaratnya: jangan pilih menu perbaikan, reset, atau inisialisasi apa pun.

### Langkah

1. Pastikan backup di Tahap 1.1 sudah dicek lengkap, **dan** uji password tanpa internet di Tahap 1.3 sudah berhasil. Kalau belum, jangan mulai.
2. Buka Command Prompt sebagai administrator: tekan **Windows + R**, ketik `cmd`, lalu tekan **Ctrl+Shift+Enter** (bukan Enter saja). Kalau Windows meminta izin, klik **Yes**. Judul jendela harus diawali **Administrator:**. Cara ini juga berjalan di Safe Mode. Jangan memakai **Windows PowerShell**, karena perintah dengan `{current}` gagal di sana.

   Selama Windows menyala, kamu boleh membuka panduan ini di PC, menyalin perintahnya dengan **Ctrl+C**, lalu menempelkannya di Command Prompt dengan **Ctrl+V**. Kalau mengetik dari HP, ketik pelan-pelan dan periksa kurung kurawal `{ }`, spasi, dan garis miring.
3. Ketik perintah ini persis, lalu tekan Enter:

   ```
   bcdedit /set {current} safeboot minimal
   ```

   Harus muncul `The operation completed successfully.` Kalau yang muncul tulisan lain (misalnya `Access is denied` atau `The parameter is incorrect`), tutup jendela, buka lagi sebagai administrator, lalu ketik ulang dengan teliti. Kalau tetap tidak berhasil, berhenti di sini dan kabari Claude. Jangan ubah BIOS.
4. Di jendela Command Prompt yang sama, ketik perintah ini, lalu tekan **Enter**. PC restart dan langsung masuk BIOS:

   ```
   shutdown /r /fw /t 0
   ```

   Kalau BIOS tampil sederhana (EZ Mode), tekan **F6**. Kalau muncul pesan error, restart PC seperti biasa, lalu begitu layar gelap tekan **Del** berulang kali. Kalau PC tidak masuk BIOS dan malah menampilkan layar masuk Windows, klik ikon power di pojok kanan bawah, pilih **Restart**, lalu begitu layar gelap tekan **Del** berulang kali.
5. Ubah dua pengaturan ini:
   - **Advanced > Storage Configuration > SATA Mode**: dari `RAID` menjadi `AHCI`.
   - **Advanced > AMD PBS > NVMe RAID mode**: dari `Enabled` menjadi `Disabled`.

   Kalau salah satu dari dua pengaturan ini tidak ketemu, jangan simpan. Buka tab **Exit**, pilih **Discard Changes and Exit**, lalu **Yes**. Windows akan menyala dalam Safe Mode: masuk dengan PIN atau password, jalankan langkah 8, restart, lalu kabari Claude.
6. Tekan **F10**, lalu pilih **Yes** untuk menyimpan dan restart.
7. Windows menyala dalam **Safe Mode**: layar hitam dengan tulisan "Safe Mode" di sudut-sudutnya. Masuk dengan PIN, atau dengan password yang berhasil di [1.3](#13-pastikan-bisa-masuk-windows-dengan-password-tanpa-internet).

   Kalau Safe Mode muncul padahal kamu belum menyimpan perubahan BIOS, jangan masuk dan jangan jalankan langkah 8. Di layar masuk, klik ikon power di pojok kanan bawah, pilih **Restart**, lalu begitu layar gelap tekan **Del** berulang kali dan lanjut dari langkah 5.
8. Buka lagi **Command Prompt** sebagai administrator (seperti langkah 2), lalu ketik:

   ```
   bcdedit /deletevalue {current} safeboot
   ```

   Harus muncul `The operation completed successfully.` Kalau yang muncul tulisan lain, tutup jendela, buka lagi sebagai administrator, lalu ketik ulang dengan teliti.
9. Restart. Windows menyala normal.
10. Pastikan berhasil: klik kanan **Start**, pilih **Device Manager**, buka **Storage controllers**. Harus ada **Standard NVM Express Controller**. Kalau tidak ada, Tahap 3 belum berhasil. Jangan centang checklist dan jangan ganti hardware dulu. Foto layar Device Manager, lalu kabari Claude.

Selesai. Jangan uninstall driver AMD RAID dari Windows. AMD menganggapnya driver penting untuk proses boot, dan driver itu tidak mengganggu walaupun tidak dipakai.

### Kalau gagal

- **Layar biru `INACCESSIBLE_BOOT_DEVICE`, atau BIOS bilang tidak ada perangkat boot:** matikan PC dengan menekan dan menahan tombol power sekitar 5 detik. Nyalakan lagi dan masuk BIOS (tekan **Del**), kembalikan **SATA Mode** ke `RAID` dan **NVMe RAID mode** ke `Enabled`, lalu simpan dengan **F10**. Windows akan menyala dalam Safe Mode. Jalankan perintah di langkah 8, lalu restart. Windows kembali seperti semula. Kabari Claude sebelum mencoba lagi.
- **Muncul "Preparing Automatic Repair" atau "Automatic Repair":** pilih **Advanced options**, lalu **Turn off your PC**. Jangan pilih **Reset this PC**. Setelah itu kembalikan pengaturan BIOS seperti poin di atas.
- **Windows terus masuk Safe Mode:** langkah 8 belum berhasil. Ulangi langkah 8, atau tekan **Windows + R**, ketik `msconfig`, buka tab **Boot**, hilangkan centang **Safe boot**, klik **OK**, lalu restart.
- **Password ditolak di Safe Mode, atau tidak ada pilihan password:** jangan menebak berkali-kali dan jangan pilih menu reset. Foto layarnya, matikan PC lewat ikon power di pojok kanan bawah, lalu kabari Claude. Jalan keluarnya memakai flashdisk installer Windows (ESD-USB) lewat **Repair your computer** (di installer versi baru: **Repair my PC**). Karena itu, jangan menimpa ESD-USB sebelum Tahap 3 berhasil.

## Tahap 4: Pasang CPU dan GPU baru

Ikuti juga manual motherboard dan kartu grafis. Langkah di bawah merangkum hal yang paling penting untuk blueVM dan kesalahan yang sering terjadi saat pertama kali membongkar PC.

### Sebelum membongkar

1. **Jalur A saja:** di Windows, buka **Settings > Apps**, cari **AMD Software**, klik **Uninstall**, lalu restart. Ini menghapus driver Radeon RX 7800 XT yang tidak dipakai lagi. Jangan uninstall item AMD lain, terutama yang berhubungan dengan chipset atau RAID.
2. Pakai PC sekitar 10 menit dulu, supaya pasta termal hangat dan kipas CPU lebih mudah dilepas.
3. Shut down Windows (bukan Restart, bukan Sleep).
4. Matikan saklar PSU dan cabut kabel listrik. Tekan tombol power PC sekali untuk membuang sisa listrik.
5. Sentuh bagian logam casing sebelum memegang komponen.

### Memasang

Setelah casing dibuka, foto semua colokan kabel di dalam PC sebelum mencabut apa pun, supaya nanti bisa dipasang kembali di tempat yang sama.

**CPU**

1. Cabut kabel kipas CPU dari motherboard. Kendurkan sekrup kipas sedikit demi sedikit secara bergantian. Lalu **putar kipas pelan-pelan ke kiri dan ke kanan** sampai terasa lepas, baru diangkat. Jangan langsung ditarik ke atas: CPU bisa ikut tercabut dan pin-pinnya bengkok.
2. Angkat tuas soket sampai tegak, lalu angkat Ryzen 7 5700X lurus ke atas.
3. Cocokkan segitiga emas kecil di pojok Ryzen 5 5500GT dengan tanda segitiga di soket. Letakkan CPU tanpa ditekan; CPU harus masuk sendiri. Kalau tidak masuk, angkat lagi dan cek posisinya. **Jangan pernah ditekan.** Lalu turunkan tuas sampai terkunci.
4. Kalau memakai kipas lama, bersihkan sisa pasta di dasar kipas dengan alkohol isopropil dan tisu, lalu oleskan pasta baru sebesar biji kacang polong di tengah CPU. Kalau memakai kipas Wraith Stealth dari kotak 5500GT, jangan tambah pasta, karena pastanya sudah terpasang.
5. Pasang kipas sesuai manualnya dan kencangkan sekrupnya bergantian. Colok kabelnya ke colokan yang sama seperti sebelumnya. Untuk kipas Wraith Stealth, colok ke **CPU_FAN1**.

Kalau ada pin CPU yang bengkok, berhenti dan kabari Claude. Jangan menyalakan PC.

BIOS P4.00 sudah mendukung 5500GT, jadi tidak perlu update BIOS.

**RAM:** pastikan kedua keping tetap di slot **DDR4_A2** dan **DDR4_B2**, sesuai saran ASRock untuk dua keping. Itu slot ke-2 dan ke-4 dihitung dari CPU; namanya juga tercetak di motherboard di samping slot.

**GPU**

1. Cabut kabel monitor dan kabel daya dari RX 7800 XT, lalu lepas sekrup braketnya di belakang casing.
2. Tekan pengunci kecil di ujung slot **PCIE1**, lalu tarik kartu lurus ke atas.
3. Pasang RTX 3070 Ti di **PCIE1**, slot x16 paling atas yang tersambung langsung ke CPU, sampai pengunci berbunyi klik. Pasang sekrup braketnya. Jangan pakai slot x16 kedua (**PCIE3**), karena slot itu hanya x4 dan lewat chipset.
4. Pakai kabel daya PCIe 8-pin yang tadi tercolok ke RX 7800 XT. Colok ke **semua** soket daya di RTX 3070 Ti sampai berbunyi klik. Kartu Founders Edition memakai satu konektor 12-pin: colok dua kabel 8-pin ke adaptor bawaan kartu, lalu adaptor ke kartu. Jangan memakai kabel bertuliskan **CPU** atau **EPS**, walaupun bentuknya mirip.
5. Cek daya PSU di stiker label PSU (angka watt, misalnya 750 W; lihat juga [bagian 4](#4-yang-perlu-disiapkan)). 750 W atau lebih: aman. 650–700 W: biasanya masih cukup, karena CPU baru hanya 65 W dan RX 7800 XT yang dayanya mirip sudah berjalan di PSU ini; foto labelnya dan kabari Claude sebelum menyalakan PC. Di bawah 650 W, atau kalau kartu butuh lebih banyak kabel 8-pin daripada yang tersedia: jangan menyalakan PC, kabari Claude dulu.

**Kabel monitor:** untuk sementara colok ke **RTX 3070 Ti**. Alasannya ada di Tahap 5.

Dengan 5500GT, slot PCIE1 berjalan sebagai PCIe 3.0, bukan 4.0. Selisih performa di game sangat kecil, sekitar 0–2% pada pengukuran RTX 3080.

### Menyalakan pertama kali

Pasang lagi panel samping casing, colok lagi kabel listrik, lalu nyalakan saklar PSU (posisi **I**).

1. Nyalakan PC. Menyala pertama kali setelah ganti CPU bisa lebih lama karena motherboard menyesuaikan RAM. Layar bisa tetap hitam beberapa saat, atau PC restart sendiri. Tunggu beberapa menit sebelum menyimpulkan ada masalah.
2. Mungkin muncul pesan seperti ini:

   ```
   New CPU installed, fTPM/PSP NV corrupted or fTPM/PSP NV structure changed.
   Press Y to reset fTPM, if you have BitLocker or encryption enabled,
   the system will not boot without a recovery key.
   Press N to keep previous fTPM record and continue system boot,
   fTPM will NOT enable in new CPU ...
   ```

   Tekan **Y**. BitLocker di PC ini mati, jadi aman. Akibatnya, PIN Windows Hello perlu dibuat ulang nanti. Tulisan persisnya bisa sedikit berbeda di BIOS ini. Kalau terlanjur menekan **N**, pesan ini biasanya muncul lagi saat menyala berikutnya, dan kamu bisa menekan **Y** saat itu. Kalau nanti Windows 11 atau installer-nya bilang PC ini tidak memenuhi syarat (misalnya soal TPM), berhenti dan kabari Claude. Penyebabnya biasanya fTPM yang mati karena tombol **N**.
3. Masuk BIOS (tekan **Del**). Pastikan CPU terbaca sebagai **Ryzen 5 5500GT** dan RAM 32 GB (bisa juga tertulis dalam MB, sekitar `32768`).
4. Bandingkan pengaturan dengan foto Tahap 1. Setelah ganti CPU, sebagian pengaturan bisa kembali ke default dengan sendirinya. Yang paling penting:
   - **Penyimpanan, Jalur A** (Tahap 3 sudah selesai): SATA Mode `AHCI`, NVMe RAID mode `Disabled`.
   - **Penyimpanan, Jalur B:** `RAID` dan `Enabled` seperti di foto, sampai Tahap 6B.
   - **CSM** harus `Disabled`, dan **Secure Boot** harus `Enabled`. Kalau sudah kembali ke default: buka **Boot > CSM**, ubah **CSM** menjadi `Disabled`, lalu buka **Security > Secure Boot** dan ubah **Secure Boot** menjadi `Enabled`. Kalau pilihan Secure Boot abu-abu, tekan **F10** dan **Yes**, lalu begitu PC mulai menyala tekan **Del** berulang kali dan ubah lagi. Kalau BIOS meminta memasang kunci (misalnya **Install Default Secure Boot Keys**), atau Secure Boot tetap tidak aktif, berhenti dan kabari Claude.
   - Jangan memilih **Load UEFI Defaults** dan jangan menyentuh kunci Secure Boot.
5. Lanjut ke Tahap 5 tanpa keluar dari BIOS.

Kalau PC sama sekali tidak mau tampil atau menyala normal setelah ganti CPU, lakukan **Clear CMOS**. Lihat [bagian ini](#pc-tidak-mau-tampil-setelah-ganti-cpu).

## Tahap 5: Pengaturan BIOS untuk blueVM

Pengaturan ini membuat iGPU tetap aktif untuk layar Fedora, menyalakan fitur virtualisasi, dan membuat RAM berjalan di kecepatan penuh.

Monitor masih tercolok ke RTX 3070 Ti karena dua hal. Pertama, saat ada kartu grafis terpasang, banyak motherboard mematikan iGPU. Kedua, layar BIOS ditampilkan lewat kartu grafis. Setelah pengaturan di bawah ini disimpan, layar BIOS pindah ke iGPU.

Letak menu bisa sedikit berbeda antarversi BIOS. Kalau tidak ketemu di tempat yang tertulis, cek tempat alternatifnya.

| Pengaturan | Letak | Nilai | Untuk apa |
|---|---|---|---|
| **SVM Mode** | Advanced > CPU Configuration | `Enabled` | Virtualisasi CPU (KVM) |
| **IOMMU** | Advanced > AMD CBS > NBIO Common Options. Di sebagian BIOS ada di dalam **NB Configuration** | `Enabled` (bukan `Auto`) | Menyerahkan GPU ke VM |
| **Enable AER Cap.** | Advanced > AMD CBS > NBIO Common Options | `Enabled`, kalau ada | Membantu pemisahan perangkat untuk VM |
| **iGPU Configuration** | Advanced > AMD CBS > NBIO Common Options > GFX Configuration | `UMA_AUTO` | iGPU tetap hidup walaupun ada RTX |
| **Primary Video Adaptor** | Advanced > AMD PBS. Di sebagian BIOS ada di dalam **Graphics Features** | `Int Graphics (IGD)` | Layar BIOS dan Fedora lewat iGPU |
| **Load XMP Setting** | OC Tweaker > DRAM Configuration | `XMP 2.0 Profile 1`, tapi baru di putaran 2 (lihat di bawah tabel) | RAM berjalan 3200 MT/s, bukan 2400 |
| **Fast Boot** | Boot | `Disabled` | Flashdisk dan menu BIOS selalu bisa dibuka |
| **CSM** | Boot > CSM | `Disabled` | Syarat Secure Boot |
| **Secure Boot** | Security > Secure Boot | `Enabled` | Keamanan |
| **AMD fTPM switch** | Advanced > CPU Configuration | Biarkan seperti sekarang, biasanya tertulis `AMD CPU fTPM` (artinya aktif). Jangan diubah | TPM untuk Windows asli |
| **Above 4G Decoding** | Advanced > PCI Configuration. Di BIOS lama ada di dekat **CSM** | `Enabled` (mungkin sudah, atau tidak bisa diubah) | Ruang alamat untuk memori kartu grafis |
| **Re-Size BAR Support** | Advanced > PCI Configuration | `Disabled` dulu | Fitur ini belum terverifikasi untuk GPU di VM |
| **SATA Mode** dan **NVMe RAID mode** | Advanced > Storage Configuration dan Advanced > AMD PBS | Jalur A: `AHCI` dan `Disabled`. Jalur B: biarkan dulu | Sudah dibahas di Tahap 3 dan 6B |

Simpan dalam dua putaran, supaya kalau layar gelap, penyebabnya mudah diketahui.

**Putaran 1: semua pengaturan di tabel kecuali XMP.** Biarkan **Load XMP Setting** seperti sekarang dulu.

1. Tekan **F10**, lalu **Yes**. PC restart.
2. Monitor yang masih tercolok ke RTX 3070 Ti akan gelap atau menampilkan "No signal". Itu wajar: tampilan sekarang pindah ke iGPU. Jangan matikan PC.
3. Cabut kabel monitor dari RTX 3070 Ti, lalu sambungkan monitor ke port **HDMI** di panel belakang motherboard dengan kabel HDMI. Mencabut dan mencolok kabel HDMI saat PC menyala itu aman. Port VGA (D-Sub) hanya sampai 60 Hz, jadi pakai HDMI. Kalau layar tetap gelap, pilih input **HDMI** lewat tombol menu di monitor.
4. Setelah gambar muncul (logo ASRock atau layar masuk Windows), restart PC lewat ikon power (di pojok kanan bawah layar masuk Windows, atau di menu **Start**). Begitu PC mulai menyala, tekan **Del** berulang kali sampai BIOS terbuka.

**Putaran 2: XMP.**

5. Buka **OC Tweaker > DRAM Configuration**, ubah **Load XMP Setting** menjadi `XMP 2.0 Profile 1`, lalu tekan **F10** dan **Yes**.
6. Begitu PC mulai menyala lagi, tekan **Del** berulang kali. Menyala pertama kali setelah XMP bisa lebih lama, dan layar bisa gelap sebentar. Di halaman utama BIOS, pastikan RAM terbaca **3200**. Kalau masih 2400, ulangi langkah 5.
7. Keluar tanpa mengubah apa pun lagi: buka tab **Exit**, pilih **Discard Changes and Exit**, lalu **Yes**.

Lalu lanjut: Jalur A ke bagian [Jalur A: menyalakan Windows dengan hardware baru](#jalur-a-menyalakan-windows-dengan-hardware-baru), Jalur B ke [6B.2](#6b2-matikan-mode-raid).

Monitor 144 Hz belum tentu bisa 144 Hz lewat HDMI. Itu bergantung pada port HDMI monitornya, bukan pada blueVM.

Kalau di HDMI motherboard layar tetap gelap lebih dari 2 menit walaupun input monitor sudah **HDMI**: tahan tombol power 5 detik sampai PC mati, sambungkan monitor kembali ke RTX 3070 Ti, nyalakan, lalu tekan **Del** berulang kali. Kalau BIOS tampil di RTX, berarti iGPU belum aktif: cek lagi **iGPU Configuration** dan **Primary Video Adaptor**. Kalau setelah putaran 2 layar gelap lebih dari 5 menit atau PC terus restart, atau kalau di kedua port layar tetap gelap, lakukan [Clear CMOS](#pc-tidak-mau-tampil-setelah-ganti-cpu), ulangi putaran 1 tanpa XMP, lalu kabari Claude.

### Jalur A: menyalakan Windows dengan hardware baru

Jalur B lewati bagian ini, karena Windows akan dipasang ulang di Tahap 6B.

1. Masuk Windows dengan **password**. PIN lama tidak berlaku lagi setelah fTPM di-reset. Buat PIN baru di **Settings > Accounts > Sign-in options > Windows Hello PIN**.
2. Cek aktivasi di **Settings > Update & Security > Activation**. Kalau tertulis belum aktif, klik **Troubleshoot**, pilih **I changed hardware on this device recently**, masuk dengan akun Microsoft, centang **This is the device I'm using right now**, lalu klik **Activate**.
3. Pasang tiga driver ini, lalu restart:
   - **AMD Chipset Software**, dari halaman driver AMD untuk chipset **B550**.
   - **Driver grafis iGPU**, dari halaman driver AMD untuk **Ryzen 5 5500GT** (paket AMD Software: Adrenalin Edition seri Polaris/Vega).
   - **Driver NVIDIA** untuk **GeForce RTX 3070 Ti**, dari https://www.nvidia.com/en-us/geforce/drivers/. Pilih sistem operasi **Windows 10 64-bit**, dan situs akan menawarkan driver terbaru yang masih mendukung Windows 10.

NVIDIA sudah mengumumkan bahwa dukungan driver untuk Windows 10 berakhir. Ini satu alasan lagi untuk pindah ke Windows 11 suatu saat nanti.

Windows 10 ini juga tidak lagi menerima update keamanan bulanan. Setelah Fedora berjalan baik selama beberapa hari, pilih salah satu jalan ini bersama Claude:

- **Daftar ESU** (Extended Security Updates): buka **Settings > Update & Security > Windows Update**, lalu klik **Enroll now**. Program ini memberi update keamanan Windows 10 sampai 12 Oktober 2027. Pendaftarannya bisa gratis (dengan mencadangkan pengaturan PC lewat Windows Backup) dan butuh akun Microsoft.
- **Upgrade ke Windows 11** lewat **Windows Update**. File dan aplikasi tetap ada, dan hardware baru ini memenuhi syarat Windows 11. Kalau upgrade tidak ditawarkan di sana, kabari Claude.

Kabari Claude sebelum memilih. Setelah update besar atau upgrade, PC mungkin langsung masuk Windows lagi (lihat [bagian ini](#setelah-fedora-terpasang-pc-langsung-masuk-windows)).

## Tahap 6A: Siapkan ruang untuk Fedora (Jalur A)

### Berapa besar

SSD 512 GB ini akan dipakai bersama oleh Windows, Fedora, dan disk VM Windows 11 milik blueVM.

- **Disarankan: 150 GB untuk Fedora.** Sekitar 25 GB untuk Fedora sendiri, sekitar 100 GB untuk disk VM Windows 11 (Windows 11 minimal butuh 64 GB), dan sisanya cadangan.
- **Minimal: 100 GB.**
- Windows sekarang memakai sekitar 267 GB. Dengan 150 GB untuk Fedora, Windows masih punya sekitar 59 GB ruang kosong.

Kalau nanti ingin memasang banyak game di VM, SSD kedua akan sangat membantu. Itu bisa ditambahkan belakangan.

### Matikan hibernasi

File hibernasi Windows (`hiberfil.sys`) ikut menghalangi pengecilan partisi, dan hibernasi tidak cocok untuk dual boot. Fast Startup di PC ini sudah mati.

1. Buka **Command Prompt** sebagai administrator (lihat Tahap 3, langkah 2).
2. Ketik `powercfg /h off`, lalu tekan **Enter**. Kalau berhasil, tidak muncul tulisan apa pun.

Tidak perlu dinyalakan lagi.

### Kecilkan partisi C:

1. Klik kanan **Start**, pilih **Disk Management**.
2. Di bagian bawah ada kotak panjang untuk SSD: partisi 100 MB, partisi besar **C:**, dan partisi Recovery 546 MB.
3. Klik kanan **C:**, pilih **Shrink Volume...**. Tunggu, Windows sedang menghitung.
4. Lihat angka di **Size of available shrink space in MB**. Kalau `153600` atau lebih, lanjut ke langkah 5. Kalau kurang, klik **Cancel** dan ikuti [bagian di bawah](#kalau-size-of-available-shrink-space-in-mb-kurang-dari-153600).
5. Kolom **Enter the amount of space to shrink in MB** sudah berisi angka. Klik kolom itu, hapus angkanya sampai kosong, lalu ketik `153600` (150 GB × 1024).
6. Cek **Total size after shrink in MB**: angkanya harus sekitar 153600 lebih kecil daripada **Total size before shrink in MB** (di Jalur A sekitar `333532`). Kalau tidak, klik **Cancel** dan ulangi dari langkah 3.
7. Klik **Shrink**.
8. Sekarang ada kotak **Unallocated** sekitar 150 GB di antara C: dan Recovery.
9. **Biarkan kosong.** Jangan klik kanan lalu "New Simple Volume". Installer Fedora akan memakai ruang kosong ini.
10. Restart Windows sekali untuk memastikan Windows masih menyala normal.

Ruang kosong di C: setelah dikecilkan sekitar 59 GB, atau sekitar 18% dari C:. Microsoft menyarankan drive sistem punya ruang kosong 10–15%, jadi ini aman.

### Kalau **Size of available shrink space in MB** kurang dari 153600

Windows tidak bisa memindahkan beberapa file sistem, misalnya **pagefile** (memori cadangan Windows) dan **restore point**. File itu membatasi seberapa jauh C: bisa dikecilkan. Coba langkah di bawah satu per satu, dan ulangi Shrink Volume setelah setiap langkah.

Setiap kali membuka **Shrink Volume** lagi, lihat **Size of available shrink space in MB**:

- `153600` atau lebih: kecilkan `153600` seperti langkah 5–7 di atas.
- Antara `102400` (100 GB) dan `153600`, setelah langkah 1 dan 2 di bawah dicoba: jangan ubah angka di kolom **Enter the amount of space to shrink in MB**, karena itu sudah angka terbesar yang bisa. Klik **Shrink**.
- Kurang dari `102400` setelah langkah 1 dan 2: klik **Cancel** dan jangan kecilkan. Nyalakan lagi pagefile (langkah 3), lalu kabari Claude.

Langkahnya:

1. **Hapus restore point lama.** Tekan **Windows + R**, ketik `systempropertiesprotection`, lalu Enter. Pilih **C:**, klik **Configure**, klik **Delete**, lalu **Continue**. Tutup jendelanya. Kalau tombol **Delete** abu-abu, berarti tidak ada restore point. Lewati langkah ini dan langkah 4.
2. **Matikan pagefile sementara.** Tekan **Windows + R**, ketik `systempropertiesperformance`, lalu Enter. Buka tab **Advanced**, lalu di bagian **Virtual memory** klik **Change**. Hilangkan centang **Automatically manage paging file size for all drives**, pilih **C:**, pilih **No paging file**, klik **Set**. Kalau muncul peringatan tentang paging file, klik **Yes**. Klik **OK** di setiap jendela. Kalau Windows meminta restart, pilih **Restart Now**; kalau tidak diminta, restart sendiri. Setelah restart, coba Shrink Volume lagi.
3. **Setelah Shrink selesai, atau kalau kamu berhenti, nyalakan lagi pagefile.** Buka jendela yang sama, centang lagi **Automatically manage paging file size for all drives**, klik **OK**, lalu restart. Jangan biarkan pagefile mati.
4. Kalau tadi kamu menghapus restore point, buat yang baru: buka lagi `systempropertiesprotection`, klik **Create**, ketik nama, misalnya `Sebelum Fedora`, lalu klik **Create** lagi dan tunggu sampai selesai.

## Tahap 6B: Pasang ulang Windows 11 (Jalur B)

**Hanya untuk Jalur B.** Kalau hasil Tahap 2 adalah Jalur A, lewati tahap ini.

Tahap ini menghapus seluruh isi SSD, termasuk Windows 10, lalu memasang Windows 11 dengan mode RAID mati. Sekitar 150 GB SSD sengaja dibiarkan kosong untuk Fedora.

Sebelum mulai, pastikan tiga hal ini:

- Backup di Tahap 1.1 sudah dicek lengkap seperti di 1.1 langkah 5.
- Halaman aktivasi di Tahap 1.2 menyebut `linked to your Microsoft account`. Kalau tidak, dan kamu juga tidak punya product key Windows, **jangan lanjutkan**, karena Windows 11 yang baru mungkin tidak bisa diaktifkan. Kabari Claude dulu.
- Kamu tahu password akun Microsoft-mu. Windows 11 memintanya saat pertama kali disiapkan.

### 6B.1 Buat flashdisk Windows 11 (sebelum ganti hardware)

Kerjakan langkah ini di Windows 10 dengan hardware lama, begitu Tahap 2 memastikan Jalur B. Saat panduan ini disusun, versi Windows 11 terbaru adalah **Windows 11 2026 Update (versi 26H2)**.

1. Colok flashdisk ESD-USB (minimal 8 GB). Isinya sekarang, installer Windows lama, akan ditimpa installer Windows 11. **Seluruh isinya akan terhapus.** Cabut flashdisk dan hard disk lain, termasuk flashdisk Fedora.
2. Buka https://www.microsoft.com/software-download/windows11.
3. Di bagian **Create Windows 11 Installation Media**, klik **Download Now**. File `MediaCreationTool.exe` terunduh.
4. Jalankan file itu, lalu klik **Yes** saat Windows meminta izin.
5. Di layar lisensi, klik **Accept**.
6. Kalau ditanya **What do you want to do?**, pilih **Create installation media for another PC**, lalu **Next**.
7. Di layar bahasa dan edisi, biarkan centang **Use the recommended options for this PC**, lalu **Next**.
8. Pilih **USB flash drive**, lalu **Next**. Pilih flashdisk-mu dari daftar, lalu **Next**.
9. Tunggu sampai muncul tulisan bahwa flashdisk sudah siap, lalu klik **Finish**. Media Creation Tool mengunduh beberapa GB, jadi bisa 30–90 menit.
10. Cabut flashdisk dan beri label "Windows 11".

Kalau Media Creation Tool tertutup sendiri atau gagal, kabari Claude. Masih ada cara lain lewat file ISO dari halaman yang sama.

### 6B.2 Matikan mode RAID

Dikerjakan dengan hardware baru, setelah Tahap 4 dan Tahap 5 selesai.

1. Kalau masih ada file yang belum di-backup, termasuk folder `blueVM-terbaru` dari [panduan pindah ke Fedora](PINDAH-KE-FEDORA.md#22-yang-kamu-kerjakan) (2.2 langkah 4 dan 2.3), nyalakan Windows 10 sekali lagi dan salin file itu. Setelah mode RAID dimatikan di langkah 3, Windows 10 tidak bisa menyala. Itu memang direncanakan. Tapi selama belum ada partisi yang dihapus atau dibuat di 6B.4, Windows 10 masih bisa dinyalakan lagi: kembalikan **SATA Mode** ke `RAID` dan **NVMe RAID mode** ke `Enabled`, lalu tekan **F10**.
2. Siapkan PC:
   - Colok **hanya** flashdisk Windows 11. **Cabut hard disk backup dan flashdisk Fedora**, supaya tidak ada yang terhapus karena salah pilih.
   - Pastikan kabel LAN tersambung ke PC.
3. Masuk BIOS (begitu PC mulai menyala, tekan **Del** berulang kali), lalu ubah dua pengaturan ini:
   - **Advanced > Storage Configuration > SATA Mode**: `AHCI`.
   - **Advanced > AMD PBS > NVMe RAID mode**: `Disabled`.
4. Jangan membuka **RAIDXpert2 Configuration Utility**. Menu seperti **Initialize Disk** atau **Delete Array** di dalamnya tidak diperlukan.
5. Tekan **F10**, lalu **Yes**. PC restart.

### 6B.3 Jalankan installer Windows 11

1. Begitu PC mulai menyala, tekan **F11** berulang kali (sekitar dua kali per detik). Jangan menunggu logo muncul. Kalau yang muncul bukan daftar boot (misalnya pesan tidak ada perangkat boot, layar biru, atau **Automatic Repair**), jangan pilih apa pun di layar itu. Tahan tombol power 5 detik sampai PC mati, nyalakan lagi, dan tekan **F11** lebih cepat.
2. Pilih flashdisk Windows 11 yang diawali **UEFI:**, lalu tekan **Enter**.

   Kalau flashdisk Windows 11 tidak muncul di daftar, atau muncul **Secure Boot Violation**, **Invalid signature detected**, atau pesan serupa: jangan mengubah kunci Secure Boot dan jangan mematikan Secure Boot sendiri. Foto layarnya dan kabari Claude. Selama belum ada partisi yang dihapus di 6B.4, Windows 10 lama masih bisa dinyalakan lagi: masuk BIOS, kembalikan **SATA Mode** ke `RAID` dan **NVMe RAID mode** ke `Enabled`, lalu tekan **F10** dan **Yes**.
3. Kalau muncul tulisan **Press any key to boot from CD or DVD**, tekan sembarang tombol.
4. **Select language settings**: biarkan apa adanya, klik **Next**.
5. **Select keyboard settings**: biarkan **US**, klik **Next**.
6. **Select setup option**: pilih **Install Windows 11**, centang **I agree everything will be deleted including files, apps, and settings**, lalu klik **Next**. Kalimat ini merujuk ke Windows 10 lama, yang memang akan dihapus.
7. **Product key**: klik **I don't have a product key**. Windows akan aktif sendiri lewat lisensi digital setelah terpasang.
8. **Select Image**: pilih **Windows 11 Pro**, lalu **Next**. Jangan pilih Pro N, Pro Education, atau Pro for Workstations. Lisensimu adalah Windows 10 Pro, dan aktivasi hanya berhasil untuk edisi yang sama.
9. **Applicable notices and license terms**: klik **Accept**.

### 6B.4 Bagi SSD untuk Windows dan Fedora

Layar **Select location to install Windows 11** menampilkan daftar disk dan partisi. Ini langkah paling penting di Tahap 6B.

> **Kenali disk yang benar.** SSD-mu adalah disk dengan ukuran total sekitar **476.9 GB**. Kenali dari ukurannya, bukan dari nomornya. Biasanya SSD adalah **Disk 0**. Kalau nomornya lain, baca "Disk 0" di langkah-langkah di bawah sebagai nomor SSD-mu. Jangan mengubah disk lain, termasuk flashdisk Windows 11.

> **Titik tanpa jalan kembali.** Begitu kamu menghapus atau membuat partisi di SSD, Windows 10 dan semua file di SSD hilang. Lanjut hanya kalau ketiganya benar:
>
> - Backup sudah dicek lengkap seperti di 1.1 langkah 5, dan hard disk backup sudah dicabut.
> - Halaman aktivasi di Tahap 1.2 menyebut `linked to your Microsoft account`, atau kamu punya product key Windows.
> - Selain SSD, yang tercolok hanya flashdisk Windows 11.
>
> Kalau ragu, tutup installer dengan tombol **X** di pojok kanan atas, atau matikan PC dengan menahan tombol power. Selama belum ada partisi yang dihapus atau dibuat, ini aman. Lalu kembalikan BIOS ke `RAID` dan `Enabled`, dan Windows 10 menyala lagi.

1. Pilih salah satu partisi milik SSD, klik **Delete Partition**, lalu setujui. Ulangi untuk setiap partisi SSD sampai yang tersisa hanya satu baris **Disk 0 Unallocated Space**, sekitar 476.9 GB.

   Daftar partisinya bisa terlihat aneh, karena Windows 10 lama dipasang dalam mode RAID. Itu wajar. Hapus saja semua partisi milik SSD.
2. Pilih **Disk 0 Unallocated Space**, lalu klik **Create Partition**.
3. Kalau kolom ukuran (dalam MB) sudah berisi angka, hapus dulu sampai kosong. Ketik `332800`, lalu klik tombol di dekat kolom itu (misalnya **Apply** atau **OK**). Angka ini sama dengan 325 GB untuk Windows.
4. Kalau muncul pesan bahwa Windows akan membuat partisi tambahan untuk file sistem, setujui.
5. Sekarang daftarnya berisi beberapa partisi baru, ditambah **Unallocated Space** sekitar 150 GB. **Ruang kosong itu untuk Fedora. Jangan disentuh.**
6. Pilih partisi baru yang paling besar (sekitar 325 GB, jenis **Primary**), lalu klik **Next**.
7. Di layar **Ready to install**, klik **Install**.

Pada cara ini, jangan memilih **Unallocated Space** lalu langsung **Next**. Kalau itu dilakukan, Windows memakai seluruh SSD.

**Cara cadangan.** Kalau tombol **Create Partition** tidak ada atau tulisannya berbeda: pilih **Disk 0 Unallocated Space**, lalu klik **Next**, dan biarkan Windows memakai seluruh SSD. Ruang untuk Fedora dibuat nanti di 6B.6, bagian **Cek ruang untuk Fedora**.

Kalau muncul pesan error yang tidak dibahas di sini, berhenti, foto layarnya, dan tanyakan ke Claude lewat HP.

Setelah **Install** diklik, Windows menyalin file dan restart beberapa kali. Instalasi kira-kira 20–40 menit. Layar bisa hitam, atau tulisan berputar lama. Jangan matikan PC. Saat PC restart pertama kali, cabut flashdisk Windows 11.

### 6B.5 Penyiapan pertama Windows 11

Setelah restart, Windows menanyakan beberapa hal. Urutannya bisa sedikit berbeda.

1. Pilih negara atau wilayah, lalu **Yes**. Pilih tata letak keyboard **US**, lalu **Yes**. Untuk keyboard kedua, klik **Skip**.
2. **Let's connect you to a network**: dengan kabel LAN, PC tersambung sendiri. Windows 11 Pro untuk pemakaian pribadi wajib tersambung ke internet dan memakai akun Microsoft di sini.

   Kalau tidak tersambung, sambungkan HP Android lewat kabel USB dan aktifkan **USB tethering** di HP. Kalau tetap gagal, kabari Claude.
3. Kalau muncul perjanjian lisensi, klik **Accept**.
4. **Let's name your device**: beri nama PC, atau klik **Skip**.
5. **How would you like to set up this device?**: pilih **Set up for personal use**.
6. Masuk dengan **akun Microsoft yang sama** dengan akun yang terhubung ke lisensi di Tahap 1.2.
7. Buat PIN.
8. Untuk pengaturan privasi, pilih sesukamu.
9. Kalau ditawari memulihkan aplikasi dan pengaturan dari PC lama, pilih **Set up as new PC**. File pribadimu dipulihkan dari backup nanti.
10. Tawaran lain, seperti OneDrive, Microsoft 365, atau Game Pass, boleh dilewati.

### 6B.6 Setelah Windows 11 menyala

Kerjakan berurutan.

**Aktivasi**

1. Buka **Settings > System > Activation**. Yang diharapkan: Windows sudah aktif dengan lisensi digital.
2. Kalau belum aktif: klik **Troubleshoot**, pilih **I changed hardware on this device recently**, masuk dengan akun Microsoft, centang **This is the device I'm using right now**, lalu klik **Activate**.
3. Kalau tetap gagal, kabari Claude. Windows tetap bisa dipakai sambil aktivasinya diurus.

**Enkripsi perangkat (Device encryption)**

Windows 11 bisa mengenkripsi SSD secara otomatis. Enkripsi melindungi data kalau PC dicuri, tapi di dual boot ada akibatnya: kalau Windows dibuka lewat menu GRUB milik Fedora, Windows meminta **kunci pemulihan 48 digit** setiap kali.

1. Buka **Command Prompt** sebagai administrator (caranya ada di bagian **Fast Startup** di bawah), ketik `manage-bde -status C:`, lalu tekan **Enter**. Lihat baris **Conversion Status**. Jangan hanya melihat Settings, karena Settings baru menampilkan **On** setelah enkripsi selesai.
   - `Fully Decrypted`: enkripsi mati. Lanjut ke bagian berikutnya.
   - Tulisan lain, misalnya `Encryption in Progress` atau `Used Space Only Encrypted`: enkripsi menyala. Lanjut ke langkah 2.
2. Pilih salah satu:
   - **Matikan (disarankan untuk panduan ini).** Buka **Settings > Privacy & security > Device encryption**, lalu geser ke **Off**. Kalau di sana sudah tertulis **Off** atau menunya tidak ada, ketik `manage-bde -off C:` di Command Prompt tadi, lalu tekan **Enter**. Tunggu sampai dekripsi selesai, bisa sampai sekitar 30 menit: jalankan lagi `manage-bde -status C:` beberapa menit sekali sampai **Conversion Status** bertuliskan `Fully Decrypted`. Keadaannya lalu sama dengan Windows 10-mu sekarang, yang juga tanpa BitLocker.
   - **Biarkan menyala**, kalau keamanan data lebih penting bagimu. Buka https://aka.ms/myrecoverykey di HP, pastikan kunci pemulihan untuk PC ini ada di sana, lalu catat **Key ID** dan 48 digit kuncinya di kertas. Mulai sekarang, buka Windows **selalu lewat F11 > Windows Boot Manager**, bukan lewat menu GRUB.

**Fast Startup**

Fast Startup aktif bawaan di Windows 11. Fitur ini membuat Windows tidak benar-benar mati saat Shut down, sehingga partisinya tidak aman dibaca dari Fedora.

1. Buka **Command Prompt** sebagai administrator: klik **Start**, ketik `cmd`, klik kanan **Command Prompt**, pilih **Run as administrator**, lalu **Yes**.
2. Ketik `powercfg /h off`, lalu tekan **Enter**. Kalau berhasil, tidak muncul tulisan apa pun. Perintah ini mematikan Fast Startup sekaligus hibernasi.

**Update dan driver**

1. Buka **Settings > Windows Update**, klik **Check for updates**. Pasang semua, restart, lalu ulangi sampai tidak ada update lagi. Update pertama bisa 30–60 menit.
2. Buka **Settings > Windows Update > Advanced options > Optional updates**, lalu pasang driver yang ditawarkan.
3. Pasang driver terbaru dari situs pembuatnya:
   - **NVIDIA** untuk **GeForce RTX 3070 Ti**, **Windows 11**, dari https://www.nvidia.com/en-us/geforce/drivers/. Per 1 Desember 2026, versinya 621.47.
   - **AMD Chipset Software**, dari halaman driver AMD untuk chipset **B550**.
   - **Driver grafis iGPU**, dari halaman driver AMD untuk **Ryzen 5 5500GT**. Ambil dari halaman 5500GT itu, karena ada paket lain dengan nama versi yang sama (26.12.1) untuk kartu Radeon baru, dan paket itu tidak cocok untuk iGPU ini.
4. Restart.

**Cek ruang untuk Fedora**

1. Klik kanan **Start**, pilih **Disk Management**.
2. Harus ada kotak **Unallocated** sekitar 150 GB di ujung SSD. **Biarkan kosong.** Jangan memakai **Extend Volume** atau **New Simple Volume**.
3. Kalau tadi memakai cara cadangan di 6B.4, kotak **Unallocated** itu belum ada. Kecilkan C: dulu sebanyak 150 GB, seperti di [Tahap 6A](#kecilkan-partisi-c). Hibernasi sudah dimatikan di bagian Fast Startup di atas.

**Pulihkan file pribadi** dari backup Tahap 1.1. Untuk ini hard disk backup boleh dicolok. Setelah selesai, cabut lagi sebelum Tahap 7.

Setelah semua ini selesai, lanjut ke Tahap 7.

## Tahap 7: Coba Fedora dari flashdisk

Tahap ini menjalankan Fedora dari flashdisk dengan hardware baru. Tidak ada yang dipasang atau diubah di SSD.

> **Sebelum menyalakan:** matikan PC, lalu cabut hard disk backup dan semua flashdisk lain, termasuk flashdisk Windows 11. Yang tercolok hanya flashdisk Fedora. Ini penting supaya di Tahap 8 nanti installer tidak bisa salah memilih disk backup. Hard disk backup baru dicolok lagi setelah Tahap 9 selesai.

1. Nyalakan dari flashdisk Fedora seperti di [Tahap 2](#menyalakan-dari-flashdisk).
2. Cek hal-hal dasar:
   - Layar tampil normal di monitor yang tercolok ke motherboard.
   - Mouse dan keyboard berfungsi.
   - Internet: tekan tombol **Windows**, ketik `Firefox`, buka, lalu buka situs apa saja.
   - Tekan tombol **Windows**, ketik `Disks`, lalu buka **Disks**. Di kolom kiri, pilih SSD 512 GB. Di gambar partisi harus ada partisi Windows dan kotak **Free Space** sekitar 160 GB (161–163 GB). Angkanya lebih besar dari 150 karena Disks menghitung 1 GB = 1000 MB, sedangkan Windows memakai 1024. Di Jalur A mungkin ada satu kotak **Free Space** kecil lagi (sekitar 617 MB) di ujung disk; itu wajar. Hanya dilihat, jangan klik tombol apa pun.

### Cek kesiapan blueVM

Buka **Terminal** (lihat Tahap 2), lalu jalankan perintah di bawah satu per satu. Foto hasilnya dan kirim ke Claude.

1. Secure Boot aktif:

   ```bash
   mokutil --sb-state
   ```

   Hasil yang diharapkan: `SecureBoot enabled`.
2. Kartu NVIDIA terlihat:

   ```bash
   lspci -nn | grep -i nvidia
   ```

   Tanda `|` (garis tegak) ada di tombol yang sama dengan `\`, biasanya di atas **Enter**. Tekan bersama **Shift**.

   Hasil yang diharapkan: dua baris, biasanya dengan kode `[10de:2482]` (GPU) dan `[10de:228b]` (audio HDMI).
3. Daftar IOMMU group. Ketik dulu perintah pendek ini:

   ```bash
   ls /sys/kernel/iommu_groups
   ```

   Kalau muncul deretan angka, IOMMU aktif; lanjut ke perintah berikutnya. Kalau tidak muncul apa-apa (langsung kembali ke baris perintah), IOMMU belum aktif di BIOS (lihat Tahap 5). Foto layarnya dan kabari Claude.

   Perintah berikutnya panjang dan mudah salah ketik. Cara paling aman: buka **Firefox** di Fedora Live, masuk ke claude.ai, lalu buka halaman panduan ini atau percakapan dengan Claude di sana. Salin perintahnya, lalu tempel di Terminal dengan **Ctrl+Shift+V**:

   ```bash
   for g in /sys/kernel/iommu_groups/*; do echo "Grup ${g##*/}:"; for d in "$g"/devices/*; do echo "  $(lspci -nns "${d##*/}")"; done; done
   ```

   Kalau tidak bisa menyalin, ketik dua perintah pendek ini satu per satu. Kalau muncul banyak baris, gulir dan foto semuanya:

   ```bash
   find /sys/kernel/iommu_groups -type l
   ```

   ```bash
   lspci -nn
   ```

   Kalau baris pertama hasil perintah panjang tadi adalah `Grup *:`, atau perintah `find` tidak menampilkan apa pun, IOMMU belum aktif di BIOS (lihat Tahap 5). Kirim semua fotonya ke Claude. Claude akan memeriksa grup yang memuat RTX 3070 Ti. Grup itu idealnya hanya berisi dua fungsi NVIDIA, ditambah perangkat bawaan AMD bernama "PCIe Dummy Host Bridge" dan "PCIe GPP Bridge". Itu normal di platform ini.
4. Memori yang dipakai iGPU dan RAM yang tersisa untuk Fedora:

   ```bash
   cat /sys/class/drm/card*/device/mem_info_vram_total
   ```

   ```bash
   free -h
   ```

   Tanda `*` (bintang) ada di tombol angka **8** di baris atas keyboard. Tekan bersama **Shift**.

   Di sini tidak ada hasil yang salah. Foto saja kedua hasilnya. Angkanya dipakai untuk menghitung pembagian RAM antara Fedora dan VM.

Selesai mencoba: kamu bisa langsung memasang Fedora tanpa mematikan PC. Baca dulu kotak peringatan di awal [Tahap 8](#tahap-8-pasang-fedora), lalu mulai dari langkah 2 Tahap 8. Kalau ingin berhenti dulu, matikan Fedora seperti di Tahap 2 bagian [Selesai](#selesai).

## Tahap 8: Pasang Fedora

> **Paling penting di tahap ini:** jangan pernah memilih opsi yang memakai atau menghapus seluruh disk. Opsi itu menghapus Windows beserta semua datanya.
>
> Dua tanda bahwa pilihanmu benar: di layar terakhir **tidak ada kotak centang** yang harus dicentang, dan tombolnya bertuliskan **Install**. Kalau tombolnya bertuliskan **Erase data and install**, atau ada kotak centang yang menyebut data akan dihapus (`erased`) atau partisi diubah (`modified`), berhenti dan klik **Back**.

Nama layar dan tombol di bawah ini dari installer berbahasa Inggris. Pilih bahasa English supaya tulisannya sama dengan panduan ini. Bahasa Fedora bisa diganti nanti setelah terpasang.

### Membuka installer

> Pastikan hanya flashdisk Fedora yang tercolok. Kalau hard disk backup atau flashdisk lain masih tercolok, matikan PC dulu, cabut, lalu mulai lagi.

1. Nyalakan dari flashdisk Fedora seperti di [Tahap 2](#menyalakan-dari-flashdisk).
2. Di jendela **Welcome to Fedora Linux**, klik **Install Fedora Linux…**. Kalau jendela itu sudah tertutup, tekan tombol **Windows**, ketik `Install`, lalu pilih **Install to Hard Drive**.

### Layar 1: Welcome to Fedora Linux

3. Pilih bahasa **English (United States)**. Di bagian **Keyboard** cukup pastikan tertulis `us`; tidak perlu diubah. Klik **Next**.

### Layar 2: Installation method

4. Lihat bagian **Destination**. Seharusnya tertulis **satu** disk saja: SSD sekitar 512 GB (bisa juga sekitar 477 GiB) dengan `(nvme0n1)` di belakang namanya.
   - Supaya layar ini aman, sebelum menyalakan PC tadi kamu sudah mencabut hard disk backup dan semua flashdisk lain (lihat awal [Tahap 7](#tahap-7-coba-fedora-dari-flashdisk)). Yang tercolok hanya flashdisk Fedora.
   - Kalau tertulis **No disks selected**, atau disk yang terpilih bukan SSD itu: klik **Change destination**. Di jendela **Select destination**, centang **hanya** disk sekitar 512 GB yang namanya diakhiri `(nvme0n1)`, pastikan disk lain tidak ikut tercentang, lalu klik **Select**.
   - Kalau di jendela itu ada disk lain selain SSD, misalnya hard disk backup atau flashdisk lain, klik **Cancel**, lalu **Quit**. Matikan PC, cabut disk itu, lalu mulai lagi dari awal Tahap 8.
   - Kalau SSD itu tidak ada di daftar, atau kamu ragu yang mana, klik **Quit** dan kabari Claude dulu. Jangan menebak. Salah pilih disk di sini bisa merusak isi disk lain.
5. Di bagian **How would you like to install?**, pilih **Share disk with other operating systems**. Keterangannya: "Keep current disk layout and use available space, to dual-boot with another OS."
6. Biarkan **Reclaim additional space** tidak dicentang.
   - Kalau kotak itu bertuliskan **Reclaim space (required)** dan tercentang sendiri, berarti ruang kosongnya kurang. **Berhenti:** klik **Quit**, lalu kabari Claude. Jangan memakai fitur reclaim di installer untuk mengecilkan Windows.
7. Klik **Next**.

Jangan pernah memilih **Use entire disk**, **Mount point assignment**, atau **Launch storage editor**.

### Layar 3: Storage configuration

8. Biarkan **Encrypt my data** tidak dicentang, lalu klik **Next**.

   Kalau dicentang, Fedora meminta kata sandi khusus setiap kali menyala, dan semua data Fedora hilang kalau kata sandi itu lupa. Windows tidak terpengaruh pilihan ini. Untuk panduan ini, tanpa enkripsi lebih sederhana.
9. Mungkin muncul kotak kuning **1 warning** di bagian atas layar, berisi `Your /boot/efi partition is less than 500 MiB...`. Itu partisi EFI milik Windows (100 MB di Jalur A, sekitar 200 MB di Jalur B), yang dipakai bersama oleh Fedora. Fedora hanya butuh sekitar 21 MB di sana. Ini hanya saran: klik **Next** sekali lagi untuk lanjut. Kalau kotaknya merah dan bertuliskan **error**, berhenti dan kabari Claude.

### Layar 4: Review and install

10. Periksa ringkasannya:
    - **Installation type** bertuliskan **Share disk with other operating systems**.
    - Tidak ada kotak centang yang harus dicentang.
    - Tombol di kiri bawah, di sebelah **Back**, bertuliskan **Install**.

    Kalau salah satunya tidak sesuai, klik **Back** dan ulangi dari langkah 4.
11. Isian **Hostname** (nama PC) boleh dibiarkan. Klik **Install**.
12. Tunggu sekitar 10–20 menit. Jangan matikan PC.
13. Setelah muncul **Successfully installed**, klik **Reboot**.
14. Saat layar gelap atau logo ASRock muncul, cabut flashdisk.

## Tahap 9: Setelah Fedora terpasang

### Menu pilihan sistem operasi

Mulai sekarang, setiap kali PC menyala muncul menu **GRUB** selama 5 detik:

- Baris **Fedora Linux** paling atas, dan otomatis dipilih kalau kamu tidak menekan apa pun.
- **Windows Boot Manager** untuk masuk Windows. Pilih dengan tombol panah, lalu tekan **Enter**.
- **UEFI Firmware Settings** untuk masuk BIOS.

**Kalau enkripsi perangkat dibiarkan menyala (Jalur B, 6B.6):** jangan masuk Windows dari menu ini, karena Windows akan meminta kunci pemulihan. Selalu pakai **F11 > Windows Boot Manager**.

Kalau enkripsi mati, coba masuk Windows sekali dari menu ini. Kalau gagal, misalnya muncul `Security Policy Violation`, pakai cara cadangan: begitu PC mulai menyala, tekan **F11** berulang kali, lalu pilih **Windows Boot Manager**. Kabari Claude kalau ini terjadi.

### Pengaturan awal

Saat Fedora menyala pertama kali, muncul beberapa layar pengaturan:

1. **Privacy**: layanan lokasi boleh dimatikan.
2. **Time Zone**: pilih kota tempatmu tinggal.
3. **Third-Party Repositories**: jangan klik **Enable Third-Party Repositories**. Langsung klik **Next**. Dengan pilihan ini mati, aplikasi Software tidak menawarkan driver NVIDIA, sehingga tidak terpasang tanpa sengaja. Bisa diaktifkan nanti.
4. **About You**: isi nama lengkap dan nama pengguna.
5. **Password**: buat password. Password ini juga dipakai untuk perintah `sudo`, jadi jangan sampai lupa.
6. Klik **Start Using Fedora Linux**.

### Update pertama

1. Buka aplikasi **Software**, lalu tab **Updates**.
2. Klik **Download**, tunggu, lalu klik **Restart & Update**.
3. PC restart dan memasang update. Tunggu sampai selesai, kira-kira 10–30 menit.

### Samakan jam Windows dan Fedora

Windows dan Linux menyimpan jam di motherboard dengan cara berbeda. Windows memakai jam lokal, Linux memakai UTC (jam dunia). Akibatnya jam di salah satu sistem bisa meleset beberapa jam. Perbaikan yang disarankan komunitas Fedora: suruh Windows memakai UTC juga. Cara ini juga aman saat pergantian jam musim panas, kalau daerahmu memakainya.

Kerjakan kedua bagian ini. Urutannya bebas.

**Di Fedora:**

1. Buka **Terminal**, ketik `timedatectl`, lalu tekan Enter.
2. Kalau ada baris `RTC in local TZ: yes`, jalankan:

   ```bash
   sudo timedatectl set-local-rtc 0
   ```

   > Kalau Terminal menampilkan `[sudo] password for ...`, ketik password Fedora-mu, lalu tekan **Enter**. Saat diketik, password-nya tidak terlihat di layar (kadang hanya muncul tanda bintang). Itu normal.

**Di Windows:**

1. Buka **Command Prompt** sebagai administrator (lihat [Tahap 3](#tahap-3-pindahkan-windows-ke-mode-biasa-jalur-a), langkah 2).
2. Ketik perintah ini persis, atau salin dari panduan ini kalau kamu membukanya di PC, lalu tekan **Enter**:

   ```
   reg add "HKLM\System\CurrentControlSet\Control\TimeZoneInformation" /v RealTimeIsUniversal /d 1 /t REG_DWORD /f
   ```

   Harus muncul `The operation completed successfully.`
3. Restart Windows.

Setelah keduanya selesai, jam di kedua sistem seharusnya benar. Kalau jam Windows masih salah, buka **Settings > Time & Language > Date & time**, lalu klik **Sync now**.

Pengaturan Windows ini tidak didokumentasikan resmi oleh Microsoft, tapi sudah lama dipakai di Windows 10 dan 11. Untuk membatalkannya, jalankan perintah yang sama dengan `/d 0`, lalu restart.

### Jangan pasang driver NVIDIA di Fedora

RTX 3070 Ti nantinya diserahkan ke VM Windows 11. Jadi **jangan pasang driver NVIDIA di Fedora**, baik dari RPM Fusion maupun dari situs NVIDIA. Sampai blueVM menyiapkan VFIO, Fedora memakai driver bawaan `nouveau` untuk kartu itu, dan itu tidak masalah. Driver NVIDIA resmi nanti dipasang di dalam VM Windows 11.

### Langkah blueVM berikutnya

Setelah Fedora berjalan, kabari Claude dengan foto hasil Tahap 7. Langkah berikutnya:

1. Memindahkan pengembangan blueVM ke Fedora: memasang git, VS Code, dan Claude Code, mengambil folder **blueVM** (dari GitHub, dari backup, atau dari partisi Windows), lalu menjalankan semua tes. Semua langkahnya ada di [panduan pindah ke Fedora](PINDAH-KE-FEDORA.md). Setelah ini blueVM dikembangkan di Fedora. Windows asli tetap ada untuk hal yang memang butuh Windows asli.
2. Menjalankan blueVM dari folder source (tanpa dipasang) dan **Host Check** di hardware asli.
3. Menyiapkan VFIO supaya RTX 3070 Ti bisa diserahkan ke VM. Langkahnya ada di panduan [Menyiapkan Fedora untuk VM Windows](BLUEVM-HOST.md).
4. Membuat VM Windows 11 dan memasang Looking Glass untuk menampilkan layarnya. Cara membuat VM-nya ada di panduan [Membuat VM Windows 11](PANDUAN-WIZARD.md).

Soal lisensi: menurut ketentuan lisensi Windows, satu lisensi berlaku untuk satu instalasi, baik di PC fisik maupun di VM. Windows 11 di dalam VM blueVM adalah instalasi terpisah dari Windows asli di PC ini, jadi butuh lisensinya sendiri.

Catatan untuk nanti: Looking Glass versi stabil B7 butuh monitor atau dummy plug HDMI/DisplayPort yang tercolok ke RTX 3070 Ti. Versi B8 yang sedang disiapkan tidak membutuhkannya. Belum perlu membeli apa pun sekarang.

Tips monitor, untuk nanti: kalau monitormu punya dua input, satu kabel bisa dari HDMI motherboard (untuk Fedora dan blueVM) dan satu lagi dari RTX 3070 Ti (untuk main game di Windows asli, dengan memindahkan input lewat tombol menu monitor). Kabel ke RTX itu biasanya juga memenuhi kebutuhan Looking Glass B7 di atas, tapi ini baru dipastikan saat blueVM dicoba. **Jangan colok kabel kedua ini dulu.** Selama kabel itu tercolok, Fedora dan Windows sama-sama melihat dua layar, padahal monitor hanya menampilkan satu input, sehingga penunjuk mouse, jendela, atau kotak login bisa hilang ke layar yang tidak terlihat. Kabel kedua dipasang bersama Claude setelah blueVM menyiapkan VFIO. Sampai saat itu, monitor cukup tersambung lewat satu kabel ke HDMI motherboard, juga saat memakai Windows asli. Dengan satu kabel itu, game di Windows asli bisa jadi berjalan di iGPU dan terasa lambat. Kalau itu terjadi, tanyakan Claude cara mengarahkan game ke RTX 3070 Ti. Kalau kabel kedua terlanjur tercolok dan layar jadi aneh, cabut saja kabel dari RTX 3070 Ti.

## Kalau ada masalah

### Windows tidak mau menyala

Layar biru `INACCESSIBLE_BOOT_DEVICE`, atau BIOS bilang tidak ada perangkat boot, biasanya berarti pengaturan penyimpanan di BIOS tidak cocok dengan cara Windows dipasang. Pengaturan BIOS bisa kembali ke default dengan sendirinya setelah ganti CPU, Clear CMOS, atau update BIOS.

1. Masuk BIOS.
2. Atur **SATA Mode** dan **NVMe RAID mode** sesuai keadaan Windows-mu:

   | Keadaan Windows | SATA Mode | NVMe RAID mode |
   |---|---|---|
   | Windows 10 lama: sebelum Tahap 3 (Jalur A) atau sebelum Tahap 6B (Jalur B) | `RAID` | `Enabled` |
   | Setelah Tahap 3 (Jalur A), atau Windows 11 yang dipasang di Tahap 6B (Jalur B) | `AHCI` | `Disabled` |

3. Simpan dengan **F10**. Windows menyala seperti biasa.

Kalau tetap tidak mau menyala, berhenti dan tanyakan ke Claude. Jangan memilih menu perbaikan atau reset Windows.

### Windows meminta kunci pemulihan BitLocker

Muncul layar biru bertuliskan **BitLocker recovery** yang meminta kunci 48 digit. Datamu tidak hilang.

1. Jangan pilih **Skip this drive**, dan jangan pilih menu reset.
2. Di HP, buka https://aka.ms/myrecoverykey dan masuk dengan akun Microsoft yang dipakai di Windows 11. Cari kunci yang **Key ID**-nya sama dengan yang tertulis di layar (cukup cocokkan 8 karakter pertama), lalu ketik 48 digitnya.
3. Setelah Windows menyala, buka Windows selalu lewat **F11 > Windows Boot Manager**, lalu kabari Claude.

### PC tidak mau tampil setelah ganti CPU

Coba **Clear CMOS** untuk mengembalikan pengaturan BIOS ke default:

1. Matikan PC, matikan saklar PSU, lalu cabut kabel listrik. Tunggu 15 detik.
2. Cari dua pin kecil berlabel **CLRCMOS1** di tepi bawah motherboard, di antara konektor kipas **CHA_FAN1** dan header USB 2.0 (gambar tata letak di manual, nomor 22). Motherboard ini tidak dilengkapi jumper cap. Tempelkan ujung obeng logam ke kedua pin sekaligus selama 5–10 detik, dan jangan sampai obeng menyentuh bagian lain. Cara lain: lepas baterai bulat (koin) di motherboard selama 5 menit, lalu pasang lagi.
3. Sambungkan monitor ke **RTX 3070 Ti**. Setelah Clear CMOS, iGPU biasanya kembali mati dan layar BIOS tampil lewat kartu grafis.
4. Colok listrik, nyalakan saklar PSU, nyalakan PC, lalu tekan **Del** berulang kali.

Setelah Clear CMOS, semua pengaturan BIOS kembali ke default. Pastikan **CSM** `Disabled` dan **Secure Boot** `Enabled` (lihat Tahap 4 langkah 4), atur ulang Tahap 5 termasuk memindahkan kabel monitor ke HDMI motherboard, lalu cek pengaturan penyimpanan dengan tabel di [bagian sebelumnya](#windows-tidak-mau-menyala).

**Jalur B dengan enkripsi perangkat yang dibiarkan menyala:** Clear CMOS, update BIOS, atau perubahan Secure Boot bisa membuat Windows 11 meminta kunci pemulihan 48 digit saat menyala berikutnya. Caranya ada di [bagian ini](#windows-meminta-kunci-pemulihan-bitlocker).

Kalau layar tetap hitam di kedua port: lihat lampu kecil **Post Status Checker** di motherboard (bertuliskan CPU, DRAM, VGA, dan BOOT). Lampu merah yang tetap menyala menunjukkan bagian yang bermasalah: CPU, memori, kartu grafis, atau penyimpanan. Foto dan kabari Claude.

Tips: setelah Windows dan Fedora berjalan baik, simpan pengaturan BIOS lewat **OC Tweaker > Save User Default** (ketik nama, lalu Enter). Setelah Clear CMOS lewat jumper, pengaturan itu bisa dimuat lagi dengan **Load User Default**; setelah itu tetap cek **SATA Mode** dan **NVMe RAID mode** dengan tabel di bagian sebelumnya. Profil ini ikut hilang kalau baterai dilepas.

### Secure Boot Violation saat menyalakan flashdisk

Pesan seperti `Secure Boot Violation`, `Invalid signature detected`, `Verification failed: (0x1A) Security Violation`, atau `SBAT` seharusnya tidak muncul dengan flashdisk Fedora 45 yang baru dibuat.

Latar belakangnya: sertifikat Secure Boot Microsoft tahun 2011 sudah kedaluwarsa pada Juni dan Oktober 2026. Itu tidak membuat PC berhenti menyala, karena firmware tidak memeriksa tanggal kedaluwarsa. Fedora 45 juga sudah membawa tanda tangan lama dan baru sekaligus.

Kalau pesan itu tetap muncul:

1. Unduh ulang Fedora 45 dan tulis ulang flashdisk dengan Fedora Media Writer.
2. Kalau masih muncul, foto pesannya dan kabari Claude. **Jangan mengubah kunci Secure Boot sendiri** (menu **Key Management**, **Clear Secure Boot Keys**, atau **Install Default Secure Boot Keys**). Belum dipastikan apakah kunci bawaan BIOS ini masih memuat sertifikat lama yang dipakai Windows 10 untuk menyala.
3. Jalan terakhir, hanya setelah berdiskusi dengan Claude: matikan Secure Boot (**Security > Secure Boot** menjadi `Disabled`, lalu **F10**), lalu pasang Fedora. Fedora yang terpasang di SSD memakai tanda tangan yang sama dengan flashdisk, jadi kalau Secure Boot dinyalakan lagi, Fedora kemungkinan besar ikut ditolak. Apakah Secure Boot dibiarkan mati atau masalahnya diperbaiki dengan cara lain, diputuskan bersama Claude. Selama Secure Boot mati, Windows Security menampilkan peringatan, dan game yang mewajibkan Secure Boot tidak mau berjalan.
   - Windows 10, dan Windows 11 (Jalur B) yang enkripsi perangkatnya sudah dimatikan di 6B.6, tetap menyala tanpa kunci pemulihan.
   - Windows 11 (Jalur B) dengan enkripsi perangkat yang dibiarkan menyala akan meminta kunci pemulihan 48 digit setelah Secure Boot diubah. Sebelum mengubahnya, siapkan kuncinya (lihat [bagian ini](#windows-meminta-kunci-pemulihan-bitlocker)).

BIOS P4.00 sudah versi terbaru untuk board ini, jadi tidak perlu mencari update BIOS.

### Flashdisk tidak muncul di boot menu

- Pastikan **Fast Boot** di tab **Boot** bernilai `Disabled`. Dalam mode Fast, PC bisa tidak mau menyala dari flashdisk. Cara mengubahnya ada di kotak **Cek Fast Boot dulu** di [Tahap 2](#menyalakan-dari-flashdisk). Ini tidak mengubah apa pun di SSD.
- Kalau **Del** dan **F11** sama sekali tidak bereaksi, masuk BIOS lewat Windows seperti di kotak **Cara memakai BIOS ASRock** di [Tahap 1.5](#15-foto-pengaturan-bios-sekarang).
- Pakai port USB di panel belakang PC.
- Pastikan memilih entri yang diawali **UEFI:**.
- Buat ulang flashdisk dengan Fedora Media Writer.

### Pemeriksaan flashdisk gagal di 4,8%

Ini kekeliruan yang sudah diketahui di Fedora, terutama untuk flashdisk yang dibuat di Windows. Flashdisk-nya biasanya baik-baik saja. Restart, lalu di menu Fedora pilih baris yang diawali **Start Fedora**, bukan **Test this media**.

### Setelah Fedora terpasang, PC langsung masuk Windows

Urutan boot di BIOS menaruh Windows di depan. Ini kadang juga terjadi setelah Windows Update.

1. Masuk BIOS (begitu PC mulai menyala, tekan **Del** berulang kali).
2. Buka tab **Boot**. Di **Boot Option #1**, pilih entri **Fedora** (biasanya disertai nama SSD).
3. Simpan dengan **F10**.

Untuk sekali jalan saja, begitu PC mulai menyala tekan **F11** berulang kali, lalu pilih **Fedora**.

### Windows tidak muncul di menu GRUB

Buka **Terminal** di Fedora, jalankan perintah ini, lalu restart:

```bash
sudo grub2-mkconfig -o /boot/grub2/grub.cfg
```

Kalau Terminal menampilkan `[sudo] password for ...`, ketik password Fedora-mu, lalu tekan **Enter**. Password-nya tidak terlihat saat diketik. Itu normal.

Sementara itu, Windows tetap bisa dibuka lewat **F11**, lalu **Windows Boot Manager**.

### Layar hitam saat Fedora menyala

Pastikan kabel monitor tercolok ke HDMI motherboard, bukan ke RTX 3070 Ti, dan **Primary Video Adaptor** di BIOS bernilai `Int Graphics (IGD)`.

## Jangan lakukan ini

- Jangan memasang Fedora selama mode AMD RAID masih aktif.
- Jangan memilih opsi installer Fedora yang memakai atau menghapus seluruh disk.
- Jangan menyentuh menu **RAIDXpert2 Configuration Utility** di BIOS (Create Array, Delete Array, Initialize, Clear Metadata), kecuali panduan ini memintanya.
- Jangan menghapus partisi EFI atau partisi Recovery, kecuali di 6B.4 (Jalur B), saat seluruh SSD memang dikosongkan.
- Jangan mematikan PC saat Shrink Volume, instalasi Windows, atau instalasi Fedora berjalan.
- Jangan menulis Fedora ke flashdisk berisi backup.
- Jangan Clear CMOS, menekan **F9**, atau memilih **Load UEFI Defaults** sebelum Tahap 3 berhasil (Jalur A) atau sebelum 6B.2 (Jalur B), kecuali PC tidak mau tampil sama sekali. Setelah itu terjadi, selalu cek **SATA Mode** dan **NVMe RAID mode** dengan tabel di [Windows tidak mau menyala](#windows-tidak-mau-menyala).
- Jangan memasang driver NVIDIA di Fedora.
- Jangan memilih **Reset this PC** kalau Windows bermasalah. Berhenti dan tanyakan dulu.
- Jangan memakai **Recover from a drive** dari flashdisk pemulihan Windows. Fitur itu menghapus semua partisi di SSD, termasuk Fedora.
- Jangan memakai **Extend Volume** atau **New Simple Volume** pada ruang kosong untuk Fedora.
- Setelah Tahap 3 atau Tahap 6B, jangan menyalakan lagi mode RAID (`RAID` atau `Enabled`). Cek kedua pengaturan itu setiap kali BIOS di-update atau di-reset.
- Jangan memakai driver `rcraid` untuk membaca RAID AMD dari Linux.

## Checklist ringkas

Centang di HP sambil berjalan. Angka dalam kurung menunjuk ke bagian panduan.

**Sebelum ganti hardware**

- [ ] Backup selesai dan sudah dicek lengkap seperti di 1.1 langkah 5, termasuk folder **blueVM** dan **.claude** (1.1)
- [ ] Halaman aktivasi menyebut `linked to your Microsoft account`, dan sudah difoto (1.2)
- [ ] Bisa masuk Windows dengan password tanpa internet, diuji setelah 1.2 (1.3)
- [ ] Flashdisk Fedora 45 sudah dibuat (1.4)
- [ ] Pengaturan BIOS sudah difoto (1.5)
- [ ] **Fast Boot** di BIOS sudah `Disabled` sebelum menyalakan flashdisk (Tahap 2)
- [ ] Jenis disk sudah dicek dari Fedora Live, dan fotonya dikirim ke Claude. Hasil: Jalur A / Jalur B (Tahap 2)
- [ ] Jalur A: Windows sudah pindah ke mode biasa, dan **Standard NVM Express Controller** muncul di Device Manager (Tahap 3)
- [ ] Jalur B: flashdisk Windows 11 sudah dibuat (6B.1)

**Ganti hardware dan sesudahnya**

- [ ] Jalur A: **AMD Software** sudah di-uninstall, tepat sebelum membongkar (Tahap 4)
- [ ] 5500GT terpasang, RTX 3070 Ti di **PCIE1** dengan kabel daya, monitor sementara ke RTX (Tahap 4)
- [ ] Pesan fTPM dijawab **Y** (Tahap 4)
- [ ] BIOS: CPU dan RAM 32 GB terbaca, pengaturan penyimpanan sesuai jalur (Tahap 4)
- [ ] BIOS: SVM, IOMMU, iGPU `UMA_AUTO`, Primary Video Adaptor `IGD`, XMP, Fast Boot mati, Re-Size BAR mati (Tahap 5)
- [ ] Monitor pindah ke HDMI motherboard, RAM terbaca 3200 (Tahap 5)
- [ ] Jalur A: Windows menyala, PIN baru dibuat, aktivasi dicek, driver terpasang (Tahap 5)
- [ ] Jalur A: C: dikecilkan sekitar 150 GB, hibernasi dimatikan (Tahap 6A)
- [ ] Jalur B: mode RAID dimatikan, Windows 11 Pro terpasang dan aktif (6B.2 sampai 6B.6)
- [ ] Jalur B: enkripsi perangkat sudah dicek, Fast Startup dimatikan, driver terpasang, dan sekitar 150 GB **Unallocated** tersisa (6B.6)
- [ ] Jalur B: file pribadi sudah dipulihkan dari backup, lalu hard disk backup dicabut lagi (6B.6)
- [ ] Fedora Live: Secure Boot aktif, RTX 3070 Ti terlihat, IOMMU group dan memori iGPU sudah difoto dan dikirim ke Claude (Tahap 7)
- [ ] Fedora terpasang dengan **Share disk with other operating systems** (Tahap 8)
- [ ] Menu GRUB menampilkan Fedora dan Windows. Fedora menyala dari GRUB, dan Windows menyala dari GRUB, atau dari **F11 > Windows Boot Manager** kalau enkripsi perangkat dibiarkan menyala (Tahap 9)
- [ ] Pengaturan awal, update pertama, dan jam sudah beres (Tahap 9)

## Sumber

Dicek antara 19 dan 20 Desember 2026. Nama menu dan tulisan di layar bisa berubah di versi yang lebih baru.

**Fedora**

- Unduh Fedora Workstation dan Fedora Media Writer: https://fedoraproject.org/workstation/download
- Rilis Fedora Media Writer: https://github.com/FedoraQt/MediaWriter/releases
- Pengumuman Fedora 45: https://fedoramagazine.org/announcing-fedora-linux-45/
- Masalah pemeriksaan flashdisk di 4,8%: https://discussion.fedoraproject.org/t/install-media-sometimes-fail-media-check-at-4-8/108478
- Masalah layar login di Fedora 45 Live: https://discussion.fedoraproject.org/t/workstation-install-image-may-boot-to-login-screen-instead-of-desktop-on-slower-systems/206518
- Uji dual boot Windows oleh tim QA Fedora: https://fedoraproject.org/wiki/QA:Testcase_dualboot_with_windows
- Langkah-langkah installer Fedora (Web UI): https://anaconda-installer.readthedocs.io/en/latest/anaconda-webui/docs/installation-steps.html
- Kode installer Fedora 45 (layar Share disk dan Review): https://github.com/rhinstaller/anaconda-webui/tree/90
- Diskusi partisi EFI 100 MB di Fedora 45: https://discussion.fedoraproject.org/t/is-it-safe-to-install-fedora-45-using-only-a-100mib-esp/207178
- Sertifikat Secure Boot Microsoft yang kedaluwarsa, dari Fedora: https://fedoramagazine.org/expiration-of-microsoft-secure-boot-keys/
- Paket shim Fedora 45: https://packages.fedoraproject.org/pkgs/shim/shim-x64/fedora-45.html
- Jam di dual boot (diskusi Fedora): https://discussion.fedoraproject.org/t/kde-laggy-after-suspend-until-reboot-your-clock-may-be-running-8-slow-dual-boot-rtc-in-local-time/203245

**Windows (Microsoft)**

- Mengganti mode pengontrol disk lewat Safe Mode: https://learn.microsoft.com/en-us/troubleshoot/windows-client/performance/changing-bios-ata-drive-causes-reboot-loop
- Layar biru INACCESSIBLE_BOOT_DEVICE: https://learn.microsoft.com/en-us/windows-hardware/drivers/debugger/bug-check-0x7b--inaccessible-boot-device
- Mengecilkan partisi (Shrink Volume): https://learn.microsoft.com/en-us/windows-server/storage/disk-management/shrink-a-basic-volume
- Mematikan hibernasi: https://learn.microsoft.com/en-us/troubleshoot/windows-client/setup-upgrade-and-drivers/disable-and-re-enable-hibernation
- Aktivasi setelah mengganti hardware: https://support.microsoft.com/en-us/windows/reactivating-windows-after-a-hardware-change-2c0e962a-f04c-145b-6ead-fb3fc72b6665
- Mengganti atau mereset PIN: https://support.microsoft.com/en-US/Windows/security/change-or-reset-your-pin-in-windows
- TPM dan Windows Hello: https://learn.microsoft.com/en-us/windows/security/hardware-security/tpm/initialize-and-configure-ownership-of-the-tpm
- Reset Secure Boot ke default (KB5085046): https://support.microsoft.com/en-us/help/5085046
- Masa berlaku sertifikat Secure Boot (KB5062710): https://support.microsoft.com/help/5062710

**Windows 11 (Microsoft)**

- Unduh Windows 11 dan Media Creation Tool: https://www.microsoft.com/software-download/windows11
- Info rilis Windows 11 (versi 26H2): https://learn.microsoft.com/en-us/windows/release-health/windows11-release-information
- Spesifikasi minimum Windows 11: https://www.microsoft.com/en-us/windows/windows-11-specifications
- Prosesor AMD yang didukung Windows 11: https://learn.microsoft.com/en-us/windows-hardware/design/minimum/supported/windows-11-25h2-supported-amd-processors
- Memasang ulang Windows (layar installer): https://support.microsoft.com/en-us/windows/reinstall-windows-d8369486-3e33-7d9c-dccc-859e2b022fc7
- Aktivasi Windows: https://support.microsoft.com/windows/activate-windows-c39005d4-95ee-b91e-b399-2820fda32227
- Enkripsi perangkat: https://support.microsoft.com/windows/device-encryption-in-windows-cf7e2b6f-3e70-4882-9532-18633605b7df
- Mencari kunci pemulihan BitLocker: https://support.microsoft.com/windows/find-your-bitlocker-recovery-key-6b71ad27-0b89-ea08-f143-056f5ab347d6
- Pemicu kunci pemulihan BitLocker: https://learn.microsoft.com/en-us/windows/security/operating-system-security/data-protection/bitlocker/recovery-overview
- Windows dengan BitLocker tidak bisa dibuka dari GRUB (masalah yang diketahui di Fedora): https://discussion.fedoraproject.org/t/windows-with-encrypted-disks-bitlocker-cant-be-booted-from-the-grub-boot-menu/72635
- Tata letak partisi Windows: https://learn.microsoft.com/en-us/windows-hardware/manufacture/desktop/configure-uefigpt-based-hard-drive-partitions
- Pemulihan bare-metal menghapus semua partisi: https://learn.microsoft.com/en-us/windows-hardware/manufacture/desktop/bare-metal-recovery?view=windows-11
- Ketentuan lisensi Microsoft: https://www.microsoft.com/en-us/useterms

**ASRock B550 Pro4**

- Manual motherboard: https://download.asrock.com/Manual/B550%20Pro4.pdf
- Panduan RAID: https://download.asrock.com/Manual/RAID/B550%20Pro4/English.pdf
- Daftar BIOS: https://www.asrock.com/mb/AMD/B550%20Pro4/bios.html
- Daftar CPU yang didukung: https://www.asrock.com/mb/productGet.asp?cat=CPU&Model=B550%20Pro4
- FAQ iGPU tetap aktif bersama kartu grafis: https://www.asrock.com/support/faq.asp?id=493

**AMD RAID dan Linux**

- Fedora hanya mendukung RAID firmware Intel dan DDF: https://fedoraproject.org/wiki/Changes/UseMdadmForBIOSRAIDInAnaconda
- Contoh disk AMD RAID yang terbaca salah di installer Fedora: https://discussion.fedoraproject.org/t/installing-on-amd-raid-0-array-samsungnvme-ssds-installer-displaying-wrong-partition-and-size/75168
- Disk "legacy" dan array di RAIDXpert2 (manual Lenovo): https://download.lenovo.com/manual/thinkstation_p8/ug/html_en/en/Configure_RAID_with_RAIDXpert2_Configuration_Utility.html
- Status driver `rcraid` komunitas: https://github.com/thopiekar/rcraid-dkms

**Driver**

- Driver chipset AMD B550: https://www.amd.com/en/support/downloads/drivers.html/chipsets/am4/b550.html
- Driver AMD untuk Ryzen 5 5500GT: https://www.amd.com/en/support/downloads/drivers.html/processors/ryzen/ryzen-5000-series/amd-ryzen-5-5500gt.html
- Driver NVIDIA: https://www.nvidia.com/en-us/geforce/drivers/
- Driver NVIDIA 621.47: https://www.nvidia.com/download/driverResults.aspx/288950/en-us/
