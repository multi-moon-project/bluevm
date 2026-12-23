# Menyiapkan Fedora untuk VM Windows

**Layar gelap, atau PC tidak mau menyala?** Langsung ke [Kalau ada masalah](#kalau-ada-masalah).

Panduan ini untuk PC Anda dengan Fedora 45 dan RTX 3070 Ti. Dengan perintah `bluevm-host` dari blueVM Anda bisa:

- menyerahkan RTX 3070 Ti ke VM Windows 11 (VM adalah komputer yang berjalan di dalam Fedora);
- memeriksa apakah Fedora sudah siap;
- membatalkan semuanya, bahkan kalau Fedora tidak bisa menampilkan gambar.

Kerjakan [Langkah demi langkah](#langkah-demi-langkah) dari atas ke bawah. Bagian sesudahnya dibaca saat perlu.

Langkah 1 sampai 8 sudah dijalankan di PC acuan pada 23 Desember 2026. Cara membatalkannya baru dicoba di VM dengan Fedora 45. Langkah 3 dan 4 menyiapkan jalan kembali sebelum RTX diserahkan; jangan dilewati. Lama waktunya diukur di VM itu; di PC Anda bisa berbeda.

**Siapkan dulu:**

- Password Fedora Anda dan internet.
- Dua file paket (file pemasang) blueVM di folder `bluevm-paket` di **Home**: `virt-manager-….noarch.rpm` dan `virt-manager-common-….noarch.rpm`. Periksa dengan aplikasi **Files**; kalau tidak ada, minta ke Claude.
- Kabel monitor di port HDMI **motherboard**, di belakang PC dekat port USB. RTX 3070 Ti belum diberi kabel monitor; kabel dayanya tetap terpasang.
- Semua flashdisk dicabut, supaya PC tidak menyala dari sana. Flashdisk Fedora disimpan di dekat PC.
- Panduan ini terbuka juga di HP, karena PC akan di-restart tiga kali. Kalau belum, minta tautannya ke Claude.
- Untuk langkah 8: kabel DisplayPort, input DisplayPort kosong di monitor, serta file ISO (isi DVD) Windows 11 dan virtio-win di folder **Downloads**. Ruang kosong di SSD Fedora paling sedikit 91 GB (kolom **Avail** dari perintah `df -h /`); kalau kurang, minta Claude membersihkan berkas kerjanya dulu.

Anda boleh berhenti di antara dua langkah. Hanya langkah 5 yang harus selesai sampai PC di-restart.

**Cara menjalankan perintah:**

1. Tekan tombol **Windows**, ketik `terminal`, lalu tekan **Enter**.
2. Salin satu perintah dari panduan ini, tempel dengan **Ctrl+Shift+V**, lalu tekan **Enter**.
3. Kata `sudo` berarti "sebagai administrator": Fedora meminta password Anda. Ketikannya tidak terlihat; itu normal. Tekan **Enter** sesudahnya.
4. Perintah selesai kalau baris yang berakhir dengan `$` muncul lagi. Sebelum itu tunggu saja, walaupun layarnya diam, dan jangan menutup Terminal. Baca hasilnya, baru lanjut.

Untuk menyalin tulisan dari Terminal, blok dengan mouse, lalu tekan **Ctrl+Shift+C**. Jangan tekan **Ctrl+C**: tombol itu menghentikan perintah.

## Pengaman di setiap perubahan

Ini yang terjadi setiap kali `bluevm-host` akan mengubah sesuatu. Cukup dibaca dulu.

- Daftar perubahannya muncul, lalu **Apply these changes? [y/N]** (terapkan perubahan ini?). Ketik `y` dan tekan **Enter** untuk setuju. Jawaban lain berarti tidak.
- Sebelum pekerjaan yang lama, layar menulis apa yang sedang dikerjakan, misalnya **Reading the boot images; this can take a minute.** (membaca file boot, bisa satu menit) atau **Building the boot image for …** (membuat file boot, bisa sampai lima menit). Sesudah itu layar diam, dan itu normal. Jangan mematikan PC sebelum perintahnya selesai.
- File yang akan diganti disalin dulu. Kalau ada yang gagal, atau Anda menekan **Ctrl+C**, keadaan sebelumnya dipulihkan otomatis. Itu juga bisa sampai lima menit; tunggu sampai selesai. **Waiting for dracut to finish, …** berarti file boot yang sedang dibuat diselesaikan dulu.
- Di akhir, layar menampilkan perintah untuk membatalkannya.

Kalau muncul **Refused** (ditolak), tidak ada yang diubah. Di bawahnya ada baris **How to fix:** (cara memperbaikinya), dalam bahasa Inggris. Kalau Anda tidak yakin artinya, jangan ditebak: foto layarnya dan kirim ke Claude.

File pribadi Anda, pengaturan BIOS, dan pengaman Fedora tidak diubah. SSD 512 GB tidak disentuh, karena Fedora ada di SSD lain. Kalau SSD 512 GB itu berisi Windows asli, Windows itu tetap bisa memakai RTX.

## Langkah demi langkah

### Langkah 1: Pasang blueVM

Paket blueVM menggantikan paket virt-manager dari Fedora. Aplikasi **Virtual Machine Manager** tetap ada, dengan tambahan menu **blueVM**.

1. Tutup Virtual Machine Manager kalau sedang terbuka, lalu jalankan:

   ```bash
   sudo dnf install ~/bluevm-paket/virt-manager-*.noarch.rpm
   ```

   Muncul daftar paket dan pertanyaan **Is this ok [y/N]:** (boleh dilanjutkan?). Daftarnya harus memuat `virt-manager` dan `virt-manager-common`; paket lain boleh ikut. Jawab `y`, lalu tunggu **Complete!** (selesai). Peringatan **skipped OpenPGP checks** (tanda tangan paket tidak diperiksa) normal, karena paket ini tidak berasal dari server Fedora. **Pending offline transaction has been invalidated** (update Fedora yang sudah diunduh dibatalkan) juga normal: jangan jalankan perintah di baris **To reschedule, run:**, karena Fedora akan menyiapkan update-nya lagi sendiri. **Nothing to do** (tidak ada yang perlu dilakukan) berarti paketnya sudah terpasang. Kalau dnf menolak dan menulis **virt-install … requires virt-manager-common** (paket `virt-install` dari Fedora meminta versi Fedora), hapus paket itu dengan `sudo dnf remove virt-install`, lalu ulangi; di PC ini paket itu tidak terpasang.
2. Pastikan yang terpasang memang paket blueVM:

   ```bash
   rpm -q virt-manager virt-manager-common
   ```

   Kedua baris harus berakhir dengan `-1.fc45.noarch`. Akhiran lain, misalnya `-5.fc45.noarch`, berarti masih paket Fedora: ulangi nomor 1. Kalau tetap sama, jangan lanjut dan kabari Claude.

Tidak perlu restart. Cara membatalkan: nomor 3 di [Mencopot blueVM](#mencopot-bluevm).

### Langkah 2: Periksa PC

```bash
sudo bluevm-host check
```

Perintah ini hanya membaca, jadi boleh dijalankan kapan saja. Hasilnya panjang; cukup cari baris yang diawali **[Error]** atau **[Warning]**. Sekarang dua baris ini memang harus ada:

```text
[Error] Passthrough GPU binding at 0000:01:00.0
[Warning] libvirt hook of blueVM
```

Artinya RTX belum diserahkan ke VM, dan penjaga VM belum dipasang (libvirt adalah layanan Fedora yang menjalankan VM). Langkah 5 dan 7 membereskannya. Jangan ikuti dulu saran **How to fix:** di bawahnya: langkah 3 dan 4 harus selesai lebih dulu. **1 check failed** (satu belum beres) di baris terakhir juga normal sekarang.

**[Warning] Memory for huge pages** juga boleh ada: memori yang bebas saat ini kurang untuk VM. Kalau ada **[Error]** atau **[Warning]** lain, berhenti dulu dan baca [Membaca hasil check](#membaca-hasil-check).

### Langkah 3: Coba entri rescue

Kerjakan langkah 3 sampai 7 bersama Claude: kabari Claude sebelum mulai.

Menu saat PC menyala punya satu baris cadangan (entri) bernama rescue, artinya penyelamat. blueVM tidak mengubahnya, jadi lewat sana Anda tetap bisa masuk ke Fedora kalau layar gelap setelah langkah 5. Cobalah sekarang, selagi semuanya normal.

1. Menu itu (namanya GRUB) di PC ini tersembunyi. Tampilkan:

   ```bash
   sudo grub2-editenv - unset menu_auto_hide
   ```

   Perintah ini tidak menulis apa-apa di layar. Untuk menyembunyikan menunya lagi nanti: `sudo grub2-editenv - set menu_auto_hide=1`.
2. Restart dari desktop: klik pojok kanan atas layar, klik ikon power, lalu pilih **Restart…**. Kalau di jendela yang muncul ada centang **Install pending software updates** (pasang update yang menunggu), **hapus dulu centangnya**. Lakukan ini di setiap restart di panduan ini; update Fedora dipasang setelah langkah 7. Lalu klik **Restart**, dan siapkan jari di tombol panah bawah.
3. Sesudah logo ASRock muncul menu hitam dengan beberapa baris **Fedora Linux**. Tekan panah bawah: hitungan waktunya berhenti. Pilih `Fedora Linux (0-rescue-…)`, lalu tekan **Enter**. Kalau terlambat, Fedora menyala seperti biasa; restart dan coba lagi.
4. Tunggu paling lama tiga menit, lalu masuk seperti biasa. Kalau desktop muncul, entri rescue berfungsi. Kalau layar menampilkan angka persen, Fedora sedang memasang update: tunggu sampai selesai dan jangan matikan PC. Sesudah itu ulangi langkah 3, karena PC menyala lagi dengan entri yang biasa.
5. Restart sekali lagi tanpa menekan apa pun. PC menyala dengan entri yang biasa.

Kalau baris `0-rescue` tidak ada, atau desktop tidak muncul, **jangan kerjakan langkah 5** dan kabari Claude. Dari layar yang macet, tahan tombol power sampai PC mati, lalu nyalakan lagi: entri yang biasa tidak berubah.

Jalan ini tidak berlaku selamanya: paling cepat pada pembaruan kernel (inti Fedora) yang ketiga, entri rescue berhenti berfungsi. Selama RTX diserahkan ke VM, `check` memperingatkan Anda kalau itu terjadi, dan menulis perintah untuk membuat entri rescue yang baru. Ulangi juga langkah 3 setiap kali Anda akan menjalankan `setup-vfio` lagi.

### Langkah 4: Foto petunjuk darurat ini

**Belum sampai langkah 5? Cukup foto petunjuk ini dengan HP; jangan dikerjakan.** Kerjakan hanya kalau setelah langkah 5 layar tetap gelap lebih dari tiga menit, atau Fedora tidak sampai ke desktop.

**Layar menampilkan angka persen, atau Installing Updates...?** Fedora sedang memasang update. Tunggu sampai PC menyala lagi sendiri, dan jangan matikan PC.

1. Kalau kabel DisplayPort sudah terpasang di RTX, cabut dulu. Pilih input **HDMI** dengan tombol di monitor. Kalau desktop muncul, PC Anda baik-baik saja: berhenti di sini.
2. Tahan tombol power 5 sampai 10 detik sampai PC mati, lalu nyalakan lagi. Di sini cara ini aman: file boot sudah tersimpan waktu PC di-restart.
3. Begitu menu hitam muncul, tekan panah bawah. Pilih baris `0-rescue`, lalu tekan **Enter**. Kalau menunya tidak muncul, ulangi nomor 2 dan tekan **F4** berulang kali begitu logo ASRock tampil.
4. Masuk seperti biasa, buka Terminal, dan jalankan:

   ```bash
   sudo bluevm-host remove-vfio
   ```

   Setelah kira-kira setengah menit muncul pertanyaannya. Jawab `y`, lalu tunggu; ini bisa sampai lima menit. Layar menulis **Building the boot image for …** (membuat file boot), lalu diam; jangan matikan PC. Berhasil kalau muncul **Applied as …** (sudah diterapkan) atau **Nothing to do.** (tidak ada yang perlu dilakukan).

   Hanya kalau muncul **Refused** (ditolak): jalankan perintah ini, jawab `y`, lalu ulangi perintah di atas.

   ```bash
   sudo bluevm-host rollback --last
   ```

5. Restart dari desktop (pojok kanan atas layar, ikon power, **Restart…**), bukan dengan tombol di casing PC. RTX dipakai Fedora lagi, seperti sebelum langkah 5.
6. Masih gelap? Kerjakan nomor 2, 3, dan 5 sekali lagi, tanpa perintah. Kalau tetap gelap, matikan PC.

Kabari Claude lewat HP, baik berhasil maupun tidak. Jangan mengulang langkah 5 sebelum itu.

### Langkah 5: Serahkan RTX 3070 Ti ke VM

Setelah langkah ini dan satu kali restart, RTX dipegang oleh **vfio-pci**, driver yang menyimpan kartu itu untuk VM. Fedora tidak bisa memakainya lagi sampai Anda membatalkan langkah ini. Layar Fedora tetap lewat HDMI motherboard, dari grafis bawaan prosesor.

1. Simpan pekerjaan Anda dan tutup aplikasi lain.
2. Jalankan:

   ```bash
   sudo bluevm-host setup-vfio
   ```

   Layar menulis **Reading the boot images; …** (membaca file boot), dan kira-kira setengah menit kemudian muncul daftarnya. Di situ harus ada dua baris **Create …/bluevm-vfio.conf** (buat file pengaturan) dan paling sedikit satu baris **Rebuild /boot/initramfs-…** (buat ulang file boot, yang dibaca PC paling awal saat menyala). Kalau tidak, jawab `n` dan kabari Claude. Baris lain hanya keterangan.
3. Jawab `y`, lalu tunggu; ini bisa sampai lima menit. Layar menulis **Building the boot image for …** (membuat file boot), lalu diam; itu normal. **Selama itu jangan mematikan PC dan jangan menutup Terminal.** Hasil yang benar memuat tiga baris ini:

   ```text
   Applied as 20261222T220007Z-setup-vfio-94bb.
   Undo: sudo bluevm-host rollback 20261222T220007Z-setup-vfio-94bb
   Restart required.
   ```

   Artinya: sudah diterapkan, cara membatalkannya, dan perlu restart. Kode panjang itu nomor perubahannya, dan di PC Anda berbeda. Di bawahnya ada pengingat tentang kabel monitor, lalu tiga langkah untuk kembali kalau desktop tidak muncul; penjelasannya ada di langkah 4. Kalau hasilnya lain, jangan restart dulu. Cari [arti pesannya](#perintah-ditolak-atau-gagal-arti-pesannya).
4. Restart dari desktop, seperti di langkah 3 nomor 2, bukan dengan tombol di casing PC.

Desktop muncul seperti biasa di monitor yang sama. Kalau layar menampilkan angka persen, Fedora sedang memasang update: tunggu sampai selesai. Kalau sesudah tiga menit layar tetap gelap, kerjakan [langkah 4](#langkah-4-foto-petunjuk-darurat-ini).

Berubah pikiran? Cara mengembalikan RTX ada di [Riwayat dan pembatalan](#riwayat-dan-pembatalan).

### Langkah 6: Pastikan RTX sudah diserahkan

```bash
sudo bluevm-host check
```

Kali ini perintahnya membaca file boot dulu, dan itu bisa lebih dari satu menit. Cari bagian ini:

```text
[OK] Passthrough GPU binding at 0000:01:00.0
     0000:01:00.0 (display, 10de:2482): driver vfio-pci.
     0000:01:00.1 (audio, 10de:228b): driver vfio-pci.
```

`display` adalah kartu grafisnya, `audio` bagian suaranya. Keduanya harus `vfio-pci`. Kalau tertulis driver lain, misalnya `nouveau`, jangan lanjut dan kabari Claude. **[Warning] libvirt hook of blueVM** masih ada; langkah 7 membereskannya.

### Langkah 7: Pasang penjaga VM

Penjaga VM (di layar disebut **hook**) menyiapkan memori saat VM menyala dan mengembalikannya saat VM berhenti. Ia juga menolak VM yang meminta perangkat yang dipakai Fedora, misalnya SSD Fedora atau keyboard.

```bash
sudo bluevm-host install-hooks
```

Jawab `y`. Selesai dalam beberapa detik, tanpa restart. Jangan menyalakan VM sebelum muncul **Applied as …** (sudah diterapkan). Untuk membatalkan: `sudo bluevm-host remove-hooks`.

Lalu jalankan `sudo bluevm-host check` sekali lagi. Baris terakhirnya harus **No problems found.** (tidak ada masalah). **1 check has a warning.** (satu peringatan) juga baik kalau peringatannya hanya **Memory for huge pages**.

Sekarang update Fedora yang menunggu boleh dipasang: restart dari desktop dan biarkan centang **Install pending software updates** terpasang. Layar menampilkan angka persen selama beberapa menit. Setelah desktop muncul, jalankan `check` sekali lagi; hasilnya harus sama.

### Langkah 8: Sambungkan DisplayPort, lalu buat VM

1. Sambungkan RTX 3070 Ti ke monitor yang sama dengan kabel DisplayPort. PC boleh tetap menyala, dan kabel HDMI tetap terpasang. Kalau monitor tidak punya input DisplayPort, kabari Claude dulu.
2. Fedora tetap tampil di input HDMI. Kalau layar gelap karena monitor pindah sendiri, pilih lagi input HDMI dengan tombol di monitor. Selama dipasang, Windows tampil di sebuah jendela di Fedora; di input DisplayPort biasanya baru setelah driver NVIDIA terpasang di dalamnya. Bagian ini belum diuji di PC asli.
3. Buat VM-nya dan pasang Windows dengan panduan [Membuat VM Windows 11](PANDUAN-WIZARD.md). Untuk memori, pilih **Balanced: 16 GiB for Windows** di sana; sisanya untuk Fedora. Panduan ini selesai di sini.

Sebelum mengembalikan RTX ke Fedora, cabut kabel DisplayPort-nya. Kalau tidak, kotak login bisa muncul di layar yang tidak terlihat. Cabut juga kabel itu kalau jendela atau penunjuk mouse hilang di Windows asli.

## Membaca hasil check

Cari dulu baris **[Error]** atau **[Warning]**-nya di sini:

| Baris | Artinya |
|---|---|
| **Passthrough GPU binding** | RTX belum diserahkan ke VM. Sebelum langkah 5 itu normal; sesudahnya kabari Claude |
| **Early binding did not take effect …** | Penyerahan RTX tidak berlaku kali ini. Normal selama PC menyala lewat entri rescue. Kalau layar gelap dengan entri yang biasa, jalankan `sudo bluevm-host remove-vfio` di sini, sebelum restart. Selain itu, restart sekali dari desktop; kalau tetap muncul, kabari Claude |
| **libvirt hook of blueVM** | Penjaga VM belum dipasang, atau bukan versi terbaru. Kerjakan [langkah 7](#langkah-7-pasang-penjaga-vm) |
| **Restart to apply …** | Perubahannya baru berlaku setelah PC di-restart |
| **Memory for huge pages** | Memori bebas saat ini kurang. Lihat [Memori untuk VM](#memori-untuk-vm) |
| **IOMMU** | Satu pengaturan BIOS mati. Lihat [Pengaturan BIOS kembali ke awal](#pengaturan-bios-kembali-ke-awal) |
| **Unfinished change …** | Satu perubahan terputus. Bereskan dulu, sebelum restart: [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |

Kalau tidak ada di tabel, ikuti saran **How to fix:** di bawah baris itu. **[Error]** harus beres sebelum VM dipakai. **[OK]** dan **[Information]** tidak perlu ditindaklanjuti.

Pemeriksaan yang sama ada di Virtual Machine Manager: klik baris **QEMU/KVM**, lalu menu **blueVM > Host Check...**. Tombol **Fix...** (perbaiki) di sebuah baris menampilkan dulu daftar perubahannya, dan baru menjalankannya setelah Anda menekan **Apply** (terapkan) dan mengisi password. Penyerahan RTX di langkah 5 tetap lewat Terminal.

## Memori untuk VM

VM memakai memori dalam potongan besar (**huge pages**) supaya cepat. Penjaga VM menyisihkannya saat VM menyala, jadi biasanya Anda tidak perlu melakukan apa pun.

Kalau VM ditolak karena memori kurang, tutup dulu aplikasi yang berat, misalnya browser. Kalau masih ditolak, restart PC, lalu sisihkan memori untuk VM sebelum membuka aplikasi lain. Angkanya `16` kalau Anda memilih **Balanced** seperti di langkah 8, atau `24` kalau **Default**.

```bash
sudo bluevm-host hugepages alloc --gib 16
```

Jawab `y`. Berhasil kalau muncul **Reserved … pages** (sudah disisihkan). Aplikasi lain tidak bisa memakai memori itu sampai PC di-restart, atau sampai Anda mengembalikannya:

```bash
sudo bluevm-host hugepages free
```

Berhasil kalau muncul **Returned … pages** (sudah dikembalikan). `sudo bluevm-host hugepages status` menampilkan pemakaiannya.

## Riwayat dan pembatalan

```bash
sudo bluevm-host history
```

Setiap baris adalah satu perubahan, yang terbaru di atas:

```text
TXID                                 OPERATION      STATE    CREATED               REBOOT
20261222T224406Z-install-hooks-1c2e  install-hooks  applied  2026-12-22T22:44:06Z
20261222T220007Z-setup-vfio-94bb     setup-vfio     applied  2026-12-22T22:00:07Z
```

`TXID` adalah nomor perubahan. Jam di `CREATED` memakai waktu dunia (UTC): tambah 7 jam untuk WIB. `pending` di kolom `REBOOT` berarti PC masih perlu di-restart. Isi kolom `STATE`:

| `STATE` | Artinya |
|---|---|
| `applied` | Berhasil diterapkan. Untuk melihat keadaan sekarang, pakai `check` |
| `rolled-back` | Sudah dibatalkan |
| `failed-restored` | Gagal, dan keadaan sebelumnya sudah dipulihkan |
| `interrupted` | Terhenti sebelum ada yang diubah. Tidak perlu dibatalkan; ulangi saja perintahnya |
| `abandoned` | [Ditutup](BLUEVM-HOST-LAMPIRAN.md#menutup-catatan-perubahan-yang-terputus) tanpa dibatalkan |
| Yang lain, misalnya `applying` | Terputus. Lihat [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |

Semua perintah pembatalan di bawah ini caranya sama: baca daftarnya, jawab `y`, lalu tunggu, kadang beberapa menit. Layar menulis apa yang sedang dikerjakan, misalnya **Restoring the boot image of …** (mengembalikan file boot). Berhasil kalau muncul **Applied as …** atau **was rolled back.** (sudah dibatalkan). Kalau muncul **Restart required.** (perlu restart), restart dari desktop, bukan dengan tombol di casing PC.

**Mengembalikan RTX ke Fedora.** Cabut dulu kabel DisplayPort dari RTX kalau terpasang. Lamanya bisa sampai lima menit, lalu restart. Sesudahnya VM yang memakai RTX tidak bisa menyala, sampai Anda mengulang langkah 3 sampai 6 dan memasang lagi kabelnya.

```bash
sudo bluevm-host remove-vfio
```

**Mencopot penjaga VM.** Berlaku seketika, tanpa restart. VM yang sedang berjalan tetap berjalan; sesudah VM itu mati, kembalikan memorinya dengan `sudo bluevm-host hugepages free --stale`. Tanpa penjaga, [sisihkan memori](#memori-untuk-vm) sendiri sebelum menyalakan VM. Memasangnya lagi: `sudo bluevm-host install-hooks`.

```bash
sudo bluevm-host remove-hooks
```

**Membatalkan satu perubahan tertentu.** Ganti `TXID` dengan nomor dari riwayat. Kalau muncul **Roll back the later one first.**, batalkan dulu perubahan yang lebih baru.

```bash
sudo bluevm-host rollback TXID
```

**Salinan file boot.** `setup-vfio` dan `remove-vfio` menyimpan file boot lama di `/var/lib/bluevm`, sekitar 160 MB untuk setiap kernel. Biarkan saja: yang tidak dipakai lagi dihapus otomatis. Jangan membagikannya; isinya memuat sebagian pengaturan PC.

## Kalau ada masalah

Pilih yang Anda lihat:

- [Layar gelap setelah langkah 5 (`setup-vfio`)](#langkah-4-foto-petunjuk-darurat-ini)
- [Layar gelap setelah update Fedora](#layar-gelap-setelah-update-fedora)
- [Menu hitam saat PC menyala tidak muncul, atau muncul `grub>`](#menu-saat-pc-menyala-tidak-muncul-menu-grub)
- [Tulisan KERNEL PANIC!](#muncul-kernel-panic)
- [Baris `0-rescue` juga gelap, atau tulisan emergency mode](#entri-rescue-juga-gagal)
- [Logo ASRock pun tidak tampil, atau `check` menulis Error di IOMMU](#pengaturan-bios-kembali-ke-awal)
- [VM tidak mau menyala](#vm-ditolak)
- [Tulisan Unfinished change, atau is not finished](#ada-perubahan-yang-belum-selesai)
- [Tulisan Refused, atau perintah berakhir dengan pesan lain](#perintah-ditolak-atau-gagal-arti-pesannya)

Kalau tidak ada di sini, kabari Claude. Sertakan hasil `sudo bluevm-host check` dan `sudo bluevm-host history`. Kalau PC tidak bisa dipakai, buka aplikasi Claude di HP: lampirkan panduan ini, kirim foto layarnya, dan tulis nomor langkah terakhir yang Anda kerjakan. Tunggu jawabannya sebelum mencoba hal lain.

### Layar gelap setelah update Fedora

1. Selama layar masih menampilkan pemasangan update (angka persen), tunggu dan jangan matikan PC.
2. Kalau layar gelap lebih dari tiga menit, tahan tombol power sampai PC mati, lalu nyalakan lagi.
3. Di menu hitam, pilih baris **Fedora Linux** yang kedua dari atas, lalu tekan **Enter**. Itu biasanya Fedora dengan kernel sebelum update.
4. Kalau desktop muncul, PC boleh dipakai. Kabari Claude. Kalau tetap gelap, kerjakan [langkah 4](#langkah-4-foto-petunjuk-darurat-ini).

### Menu saat PC menyala tidak muncul (menu GRUB)

Setelah langkah 3 menunya selalu muncul. Kalau tidak, begitu logo ASRock tampil, tekan **F4** berulang kali sampai menunya muncul. Atau tekan **Esc**, satu kali saja. Kalau yang muncul `grub>`, ketik `normal`, tekan **Enter**, lalu segera tekan tombol panah supaya menunya tidak hilang lagi.

### Muncul KERNEL PANIC!

Kelihatannya menakutkan, tetapi file Anda tidak hilang: kernel, yaitu inti Fedora, hanya gagal membaca file boot-nya. Ini bisa terjadi kalau PC mati mendadak selagi file boot diubah.

1. Cabut kabel DisplayPort dari RTX kalau terpasang. Tekan tombol reset, atau tahan tombol power sampai PC mati dan nyalakan lagi. Di menu hitam, pilih baris `0-rescue`.
2. Setelah desktop muncul, restart dari desktop. Kali ini jangan menekan apa pun di menu hitam, supaya PC memakai entri yang biasa. Di VM percobaan, entri itu sesudahnya menyala lagi.
3. Kalau di PC Anda entri itu tetap gagal, masuk lagi lewat entri rescue dan buat ulang file boot dengan perintah ini. Tunggu beberapa menit sampai baris yang berakhir dengan `$` muncul lagi, lalu restart dari desktop.

   ```bash
   sudo dracut --regenerate-all --force
   ```

### Entri rescue juga gagal

File Anda tidak hilang; yang bermasalah hanya cara Fedora menyala.

1. Matikan PC dengan tombol power, nyalakan lagi, dan coba baris **Fedora Linux** yang lain di menu hitam. Tulisan **emergency mode** (mode darurat) di entri rescue berarti kernel lamanya sudah dihapus oleh update.
2. Kalau layar di HDMI gelap sejak PC dinyalakan, lihat [Pengaturan BIOS kembali ke awal](#pengaturan-bios-kembali-ke-awal).
3. Kalau keduanya tidak membantu, jangan mencoba hal lain. Matikan PC dan kabari Claude lewat HP. Siapkan flashdisk Fedora: PC masih bisa dinyalakan dari sana.

Kalau Anda pernah mengatur SSH (masuk dari komputer lain), perintah `sudo bluevm-host …` di panduan ini juga bisa dijalankan dari sana.

### Pengaturan BIOS kembali ke awal

Ini bisa terjadi setelah BIOS di-reset atau diperbarui. Tandanya: layar di HDMI gelap sejak PC dinyalakan, atau `check` menulis **[Error] IOMMU** (fitur prosesor yang memisahkan perangkat milik VM dari Fedora). Kalau di bawahnya tertulis **Interrupt remapping is off …**, sebabnya lain dan langkah-langkah ini tidak menolong: kabari Claude. Kalau VM masih bisa menyala sebelum update Fedora terakhir, restart dulu dan pilih baris **Fedora Linux** kedua di menu hitam.

1. Matikan PC. Kalau layar di HDMI motherboard gelap, sambungkan monitor ke RTX 3070 Ti, atau pilih input DisplayPort kalau kabelnya sudah terpasang.
2. Nyalakan PC, lalu tekan **Del** berulang kali sampai BIOS terbuka.
3. Kembalikan empat pengaturan: **SVM Mode** `Enabled`, **IOMMU** `Enabled`, **iGPU Configuration** `UMA_AUTO`, dan **Primary Video Adaptor** `Int Graphics (IGD)`. Letaknya ada di tabel [Tahap 5 panduan dual boot](PANDUAN-DUALBOOT.md#tahap-5-pengaturan-bios-untuk-bluevm). Jangan mengubah **SATA Mode** dan **NVMe RAID mode**.
4. Tekan **F10**, lalu **Yes**. Layar di RTX menjadi gelap. Itu wajar: kembalikan monitor ke HDMI motherboard.

**Berhenti di sini.** Bagian lain di panduan dual boot itu untuk memasang Windows dan Fedora dari awal; jangan dikerjakan. Kabari Claude untuk pengaturan lainnya, misalnya **Secure Boot**.

### VM ditolak

Di jendela blueVM, klik **Details** untuk melihat pesan lengkapnya. Kalau ada tulisan **blueVM hook:**, baca bagian sesudahnya.

| Pesannya memuat | Yang perlu dilakukan |
|---|---|
| **free memory**, **The memory ran out**, atau **Choose a profile with less memory** | Memori kurang. Lihat [Memori untuk VM](#memori-untuk-vm) |
| **is driven by the host driver** | RTX masih dipakai Fedora. Restart dari desktop ke entri yang biasa. Kalau tetap ditolak, jalankan `sudo bluevm-host check` |
| **must be manually detached from the host** | Sama seperti di atas. Jangan pernah menjalankan `virsh nodedev-detach`, walaupun disarankan di internet: desktop bisa membeku |
| **must stay with the host** | VM itu meminta layar, SSD, atau keyboard yang dipakai Fedora. Klik dua kali VM-nya di Virtual Machine Manager, buka **View > Details**, pilih perangkat itu di daftar kiri, lalu klik **Remove** (keluarkan) |
| **Could not open '….iso': Permission denied** | VM belum boleh membaca file ISO. Di tab **Setup**, klik **Fix Permissions...** (perbaiki izin), lalu **OK**, dan nyalakan VM lagi |
| **unable to map backing store for guest RAM** | Memori belum disisihkan, biasanya karena penjaga VM belum dipasang. Kerjakan [langkah 7](#langkah-7-pasang-penjaga-vm) |
| **Timeout was reached** sesaat setelah `install-hooks` | Nyalakan VM sekali lagi |
| Pesan lain | Foto layarnya dan kabari Claude |

**Copot penjaga VM hanya kalau penjaganya sendiri yang rusak:** pesannya memuat **cannot execute binary … Permission denied** atau **blueVM hook: internal error**. Tulisan **internal error** di depan **blueVM hook:** ada di setiap penolakan, dan bukan tanda penjaganya rusak.

```bash
sudo bluevm-host remove-hooks
```

Kalau perintah itu gagal, hapus filenya langsung:

```bash
sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm
```

Keduanya berlaku seketika, tanpa restart. [Sisihkan memori](#memori-untuk-vm) sendiri, nyalakan VM, dan kabari Claude. Jangan mematikan SELinux, pengaman Fedora yang mungkin disebut di pesannya.

### Ada perubahan yang belum selesai

Satu perubahan terputus, misalnya karena listrik padam. Selama itu belum dibereskan, `bluevm-host` menolak perubahan lain.

1. Kalau `bluevm-host` masih berjalan di jendela Terminal lain, tunggu sampai selesai.
2. Jalankan `sudo bluevm-host check` dan cari **Unfinished change …** (perubahan yang belum selesai). Kalau tidak ada, ulangi saja perintah Anda tadi.
3. Kalau ada, batalkan perubahan yang terputus:

   ```bash
   sudo bluevm-host rollback --last
   ```

4. Restart dari desktop kalau diminta, lalu ulangi perintah yang terputus tadi.

**Pembatalannya juga gagal.** Kalau muncul **Finish with these commands:** (selesaikan dengan perintah ini), jangan restart dulu. Salin perintah-perintah di bawahnya, dan jalankan satu per satu sampai yang terakhir. Sesudah itu jalankan `sudo bluevm-host check`. Kalau masih ada **Unfinished change …**, kabari Claude.

### Perintah ditolak atau gagal: arti pesannya

Cukup baca kalimat-kalimat terakhir di layar.

| Pesan | Artinya |
|---|---|
| **Nothing was changed.** atau **Interrupted; nothing was changed.** | Anda tidak menjawab `y`, atau menekan **Ctrl+C** sebelum menjawab. Tidak ada yang berubah |
| **The previous state was restored.** | Gagal atau dihentikan, dan PC sudah seperti semula. Perintahnya boleh diulang |
| **Finish with these commands:** | Pemulihannya belum lengkap. Lihat [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |
| **Refused** | Ditolak, tidak ada yang berubah. Baca baris **How to fix:** di bawahnya |
| **installing updates; wait until it finishes**, atau **changing packages or boot files; wait until …** | Fedora sedang memasang update atau membuat file boot. Tunggu sampai selesai, lalu ulangi |
| **Something changed while this command waited**, atau **Another bluevm-host … is still working** | Keadaan PC berubah saat Anda membaca daftarnya, atau `bluevm-host` lain masih bekerja. Tunggu sebentar, lalu ulangi |
| **bluevm-host has finished this change in the meantime** | Perubahan yang mau Anda batalkan ternyata sudah selesai dengan baik. Tidak ada yang dibatalkan; lanjutkan seperti biasa |
| **Needs root** | Kata `sudo` belum ditulis |
| **command not found** | blueVM belum terpasang, atau hilang setelah Fedora naik versi. Kerjakan [langkah 1](#langkah-1-pasang-bluevm) |

Kalau Claude meminta [angka hasilnya](BLUEVM-HOST-LAMPIRAN.md#angka-hasil-perintah), jalankan `echo $?` tepat sesudah perintah itu.

## Pembaruan Fedora dan blueVM

**Fedora memperbarui kernel.** Tidak perlu persiapan: kernel baru otomatis memakai pengaturan RTX yang sama.

**Ada paket blueVM yang lebih baru.**

1. Hapus dua file lama dari folder `bluevm-paket`, lalu simpan dua file yang baru di sana.
2. Pasang seperti di [langkah 1](#langkah-1-pasang-bluevm). Kalau muncul **Nothing to do**, nomor versinya sama. Pakai perintah ini:

   ```bash
   sudo dnf reinstall ~/bluevm-paket/virt-manager-*.noarch.rpm
   ```

3. Kalau penjaga VM sudah dipasang, kerjakan [langkah 7](#langkah-7-pasang-penjaga-vm) lagi, supaya penjaganya ikut versi baru.

**Sebelum menaikkan Fedora ke versi baru, misalnya 46,** tanyakan dulu ke Claude apakah paket blueVM untuk versi itu sudah ada. Setelah naik versi, menu blueVM hilang sampai paket barunya Anda pasang seperti di langkah 1. RTX tetap diserahkan ke VM.

## Mencopot blueVM

Baru sampai langkah 1? Cukup nomor 3. Selain itu kerjakan semua nomor. Tanpa nomor 1 dan 2, RTX tetap terkunci untuk VM dan penjaga VM tetap bekerja walaupun blueVM sudah tidak ada.

1. Matikan semua VM, dan cabut kabel DisplayPort dari RTX kalau terpasang. Lalu jalankan dua perintah ini, satu per satu:

   ```bash
   sudo bluevm-host remove-hooks
   ```

   ```bash
   sudo bluevm-host remove-vfio
   ```

2. Restart dari desktop.
3. Pasang paket Fedora lagi. Daftarnya menulis **Downgrading** (menurunkan versi); itu normal. Jawab `y`.

   ```bash
   sudo dnf distro-sync virt-manager virt-manager-common
   ```

4. Hapus catatan dan salinannya. Sesudah ini tidak ada yang bisa dibatalkan dengan `rollback`.

   ```bash
   sudo rm -rf /var/lib/bluevm /run/bluevm /var/log/bluevm-host.log
   ```

VM dan isinya tidak ikut terhapus.

## Menghapus blueVM secara manual (Removing blueVM by hand)

Pakai bagian ini hanya kalau `bluevm-host` sudah tidak ada atau selalu gagal.

1. Hapus penjaga VM. Ini berlaku seketika.

   ```bash
   sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm
   ```

2. Batalkan penyerahan RTX. Cabut dulu kabel DisplayPort dari RTX kalau terpasang. Tunggu beberapa menit sampai baris yang berakhir dengan `$` muncul lagi.

   ```bash
   sudo rm -f /etc/modprobe.d/bluevm-vfio.conf /etc/dracut.conf.d/bluevm-vfio.conf && sudo dracut --regenerate-all --force
   ```

3. Hanya kalau `setup-iommu` pernah mengubah sesuatu (di PC ini tidak): kembalikan pengaturan boot dengan [lampiran](BLUEVM-HOST-LAMPIRAN.md#membatalkan-setup-iommu-secara-manual).
4. Restart dari desktop, lalu periksa RTX. Di bawah kartu grafisnya harus tertulis **Kernel driver in use: nouveau**, driver bawaan Fedora.

   ```bash
   lspci -nnk -s 01:00
   ```

5. Kerjakan nomor 3 dan 4 di [Mencopot blueVM](#mencopot-bluevm).
