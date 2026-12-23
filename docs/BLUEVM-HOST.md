# Menyiapkan Fedora untuk VM Windows

Panduan ini untuk PC Anda dengan Fedora 45 dan RTX 3070 Ti. Dengan perintah `bluevm-host` dari blueVM Anda bisa:

- menyerahkan RTX 3070 Ti ke VM Windows 11 (VM adalah komputer yang berjalan di dalam Fedora);
- memeriksa apakah Fedora sudah siap;
- membatalkan semuanya, juga kalau layar tetap gelap.

Kerjakan [Urutan di PC ini](#urutan-di-pc-ini) dari atas ke bawah. Bagian lain dibaca saat perlu: [Membaca hasil check](#membaca-hasil-check), [Kalau ada masalah](#kalau-ada-masalah), [Memori untuk VM](#memori-untuk-vm), [Riwayat dan pembatalan](#riwayat-dan-pembatalan), [Pembaruan Fedora dan blueVM](#pembaruan-fedora-dan-bluevm), dan [Sebelum blueVM dicopot](#sebelum-bluevm-dicopot).

Urutan ini sudah dicoba di VM dengan Fedora 45, tetapi belum di PC ini. Lama waktu yang tertulis juga diukur di VM itu.

**Siapkan dulu:**

- Password Fedora Anda.
- Dua file paket blueVM, di folder `bluevm-paket` di dalam folder Home.
- Monitor tersambung ke port HDMI **motherboard**. RTX 3070 Ti belum diberi kabel.
- Semua flashdisk sudah dicabut.
- Panduan ini terbuka juga di HP, karena PC akan di-restart tiga kali.

**Cara menjalankan perintah:** tekan tombol **Windows**, ketik `terminal`, lalu tekan **Enter**. Salin perintah dari panduan ini, tempel dengan **Ctrl+Shift+V**, dan tekan **Enter**. Jalankan satu perintah, baca hasilnya, baru lanjut. Kata `sudo` di depan perintah berarti "sebagai administrator": Fedora meminta password Anda, dan ketikannya tidak terlihat. Itu normal.

## Pengaman di setiap perubahan

1. `bluevm-host` menampilkan dulu daftar perubahannya.
2. Lalu ia bertanya **Apply these changes? [y/N]** (terapkan perubahan ini?). Ketik `y` dan tekan **Enter** untuk setuju. Jawaban lain berarti tidak, dan muncul **Nothing was changed.** (tidak ada yang diubah).
3. File yang akan diganti disalin dulu.
4. Kalau ada yang gagal di tengah jalan, atau Anda menekan **Ctrl+C**, keadaan sebelumnya dipulihkan otomatis. Tunggu sampai selesai; ini bisa makan waktu satu sampai dua menit.
5. Di akhir, layar menampilkan perintah untuk membatalkannya.

Kalau yang muncul **Refused** (ditolak), tidak ada yang diubah. Ikuti saran di baris **How to fix:** di bawahnya.

SSD 512 GB, pengaturan BIOS, dan pengaman Fedora tidak disentuh.

## Urutan di PC ini

### Langkah 1: Pasang blueVM

Paket blueVM menggantikan paket virt-manager dari Fedora. Aplikasi **Virtual Machine Manager** tetap ada, dengan tambahan menu **blueVM**.

1. Tutup Virtual Machine Manager kalau sedang terbuka, lalu jalankan:

   ```bash
   sudo dnf install ~/bluevm-paket/virt-manager-*.noarch.rpm
   ```

   Daftarnya memuat `virt-manager` dan `virt-manager-common`. Jawab `y`. Baris terakhir harus **Complete!** (selesai). Peringatan **skipped OpenPGP checks** normal, karena paket ini tidak berasal dari server Fedora.
2. Pastikan yang terpasang memang paket blueVM:

   ```bash
   rpm -q virt-manager virt-manager-common
   ```

   Kedua baris harus berakhir dengan `-1.fc45.noarch`. Akhiran lain, misalnya `-5.fc45.noarch`, berarti masih paket Fedora.

Tidak perlu restart. Cara membatalkan: [Sebelum blueVM dicopot](#sebelum-bluevm-dicopot).

### Langkah 2: Periksa PC

```bash
sudo bluevm-host check
```

Perintah ini hanya membaca, jadi boleh dijalankan kapan saja. Hasilnya panjang; cukup cari baris yang diawali **[Error]** atau **[Warning]**. Sekarang dua baris ini memang harus ada:

```text
[Error] Passthrough GPU binding at 0000:01:00.0
[Warning] libvirt hook of blueVM
```

Artinya RTX belum diserahkan ke VM dan penjaga VM belum dipasang. Langkah 5 dan 7 membereskannya. **[Warning] Memory for huge pages** juga boleh ada: memori yang bebas saat ini kurang untuk VM.

Kalau ada **[Error]** atau **[Warning]** lain, berhenti dulu dan baca [Membaca hasil check](#membaca-hasil-check).

### Langkah 3: Coba entri rescue

Entri rescue adalah cara cadangan untuk menyalakan Fedora. blueVM tidak mengubahnya, jadi lewat situ Anda bisa masuk kalau layar tetap gelap setelah langkah 5. Cobalah sekarang, selagi semuanya masih normal.

1. Daftar pilihan saat PC menyala (menu GRUB) di PC ini tersembunyi. Tampilkan:

   ```bash
   sudo grub2-editenv - unset menu_auto_hide
   ```

   Perintah ini tidak menulis apa-apa di layar. Mulai sekarang menunya muncul beberapa detik setiap kali PC menyala. Untuk menyembunyikannya lagi nanti: `sudo grub2-editenv - set menu_auto_hide=1`.
2. Restart PC seperti biasa.
3. Begitu menunya muncul, tekan tombol panah bawah sampai baris `Fedora Linux (0-rescue-…)` terpilih, lalu tekan **Enter**.
4. Masuk seperti biasa. Kalau desktop muncul, entri rescue berfungsi.
5. Restart sekali lagi tanpa menekan apa pun. PC menyala dengan entri yang biasa.

Kalau baris `0-rescue` tidak ada, atau desktop tidak muncul, **jangan kerjakan langkah 5** dan kabari Claude. Dari layar yang macet, tahan tombol power sampai PC mati, lalu nyalakan lagi: entri yang biasa tidak berubah.

### Langkah 4: Siapkan jalan kembali

Foto bagian ini dengan HP. Pakai kalau setelah langkah 5 layar tetap gelap lebih dari tiga menit, atau Fedora tidak sampai ke desktop:

1. Tahan tombol power sampai PC mati, lalu nyalakan lagi.
2. Di menu, pilih baris `0-rescue`, tekan **Enter**, dan masuk seperti biasa.
3. Buka Terminal dan jalankan:

   ```bash
   sudo bluevm-host rollback --last
   ```

   Daftarnya harus memuat **Remove /etc/modprobe.d/bluevm-vfio.conf**. Jawab `y`, lalu tunggu sampai muncul **was rolled back.** (sudah dibatalkan).
4. Restart PC seperti biasa. RTX dipakai Fedora lagi, seperti sebelum langkah 5.

### Langkah 5: Serahkan RTX 3070 Ti ke VM

Mulai restart berikutnya, RTX dipegang oleh **vfio-pci**, driver yang menyimpan kartu itu untuk VM. Fedora tidak bisa memakainya lagi sampai Anda membatalkan langkah ini. Layar Fedora tetap lewat HDMI motherboard, dari grafis bawaan prosesor.

1. Simpan pekerjaan Anda dan tutup aplikasi lain.
2. Jalankan:

   ```bash
   sudo bluevm-host setup-vfio
   ```

   Setelah 15 sampai 30 detik muncul daftarnya: dua file pengaturan baru (**Create**) dan file boot yang dibuat ulang (**Rebuild /boot/initramfs-…**), yaitu file yang dibaca PC paling awal saat menyala.
3. Jawab `y`. Sesudah itu layar diam selama dua sampai lima menit. Tunggu saja. Hasil yang benar berakhir seperti ini:

   ```text
   Applied as 20261222T220007Z-setup-vfio-94bb.
   Undo: sudo bluevm-host rollback 20261222T220007Z-setup-vfio-94bb
   Restart required.
   ```

   Kode panjang itu nomor perubahannya, dan di PC Anda berbeda. Kalau hasilnya lain, jangan restart dulu. Cari pesannya di [Kalau ada masalah](#kalau-ada-masalah).
4. Restart lewat menu Fedora. **Jangan memakai tombol reset atau tombol power sekarang:** file boot yang baru ditulis bisa belum tersimpan, dan PC bisa gagal menyala.

Desktop muncul seperti biasa di monitor yang sama. Kalau tidak, pakai langkah 4.

### Langkah 6: Pastikan RTX sudah diserahkan

```bash
sudo bluevm-host check
```

Kali ini perintahnya bisa diam lebih dari satu menit. Cari bagian ini:

```text
[OK] Passthrough GPU binding at 0000:01:00.0
     0000:01:00.0 (display, 10de:2482): driver vfio-pci.
     0000:01:00.1 (audio, 10de:228b): driver vfio-pci.
```

`display` adalah kartu grafisnya, `audio` bagian suaranya. Keduanya harus `vfio-pci`.

### Langkah 7: Pasang penjaga VM

Penjaga VM (di layar disebut **hook**) bekerja setiap kali VM menyala dan berhenti. Ia menyiapkan memori untuk VM, mengembalikannya, dan menolak VM yang akan mengambil perangkat yang dibutuhkan Fedora, misalnya SSD Fedora atau keyboard.

```bash
sudo bluevm-host install-hooks
```

Jawab `y`. Selesai dalam beberapa detik, tanpa restart. Jangan menyalakan VM sebelum muncul **Applied as …**. Untuk membatalkan: `sudo bluevm-host remove-hooks`.

Lalu jalankan `sudo bluevm-host check` sekali lagi. Baris terakhirnya harus **No problems found.** (tidak ada masalah). **1 check has a warning.** (satu peringatan) juga baik kalau peringatannya hanya **Memory for huge pages**.

### Langkah 8: Sambungkan DisplayPort, lalu buat VM

1. Sambungkan RTX 3070 Ti ke monitor yang sama dengan kabel DisplayPort. Kabel HDMI di motherboard tetap terpasang.
2. Fedora tetap tampil di input HDMI. Kalau monitor pindah sendiri dan layarnya gelap, pilih lagi input HDMI dengan tombol di monitor. Layar Windows nanti muncul di input DisplayPort. Bagian ini belum diuji di PC asli.
3. Buka **Virtual Machine Manager** dan masukkan password. Kalau muncul **Timeout was reached** (waktunya habis), klik dua kali baris **QEMU/KVM** dan coba lagi.
4. Klik baris **QEMU/KVM**, lalu pilih menu **blueVM > New Windows VM...**.

## Membaca hasil check

| Tanda | Artinya | Yang perlu dilakukan |
|---|---|---|
| **[OK]** | Siap | Tidak ada |
| **[Information]** | Keterangan, bukan masalah | Tidak ada |
| **[Warning]** | Ada yang belum lengkap | Ikuti baris **How to fix:** di bawahnya |
| **[Error]** | Harus dibereskan dulu sebelum VM dipakai | Ikuti baris **How to fix:** di bawahnya |

Baris terakhir menghitung semuanya, misalnya **1 check failed. 1 check has a warning.** (satu error, satu peringatan). Jam di layar memakai waktu dunia (UTC): tambah 7 jam untuk WIB. Kalau muncul **Needs root to check**, ulangi dengan `sudo`.

Baris yang mungkin Anda temui:

| Baris | Artinya |
|---|---|
| **Restart to apply …** | Perubahannya baru berlaku setelah PC di-restart |
| **Memory for huge pages** | Memori bebas saat ini kurang. Lihat [Memori untuk VM](#memori-untuk-vm) |
| **IOMMU** dengan tanda **[Error]** | Satu pengaturan BIOS mati. Lihat [setup-iommu](#setup-iommu-tidak-perlu-di-pc-ini) |
| **Unfinished change …** | Satu perubahan terputus. Lihat [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |
| **Devices that stay with the host**, **The rescue entry is the fallback**, **SELinux and libvirt hooks** | Keterangan biasa: perangkat yang tetap milik Fedora, jalan masuk cadangan, dan izin untuk penjaga VM |
| **libvirt group** | Fedora meminta password saat Anda membuka Virtual Machine Manager. Itu lebih aman, jadi abaikan usul perintah `sudo usermod …` |

## Memori untuk VM

VM memakai memori dalam potongan besar (**huge pages**) supaya cepat. Penjaga VM menyiapkannya saat VM menyala dan mengembalikannya saat VM berhenti. Biasanya Anda tidak perlu melakukan apa pun.

Kalau VM ditolak karena memori kurang, tutup dulu aplikasi yang berat, misalnya browser. Kalau masih ditolak, restart PC, lalu pesan memorinya sebelum membuka aplikasi lain. Angkanya adalah memori VM: `16` untuk profil **Balanced**, `24` untuk profil **Default**.

```bash
sudo bluevm-host hugepages alloc --gib 16
```

Aplikasi lain tidak bisa memakai memori itu sampai PC di-restart, atau sampai Anda mengembalikannya:

```bash
sudo bluevm-host hugepages free
```

`sudo bluevm-host hugepages status` menampilkan pemakaiannya.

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

`TXID` adalah nomor perubahan. `pending` di kolom `REBOOT` berarti PC masih perlu di-restart. Isi kolom `STATE`:

| `STATE` | Artinya |
|---|---|
| `applied` | Berhasil diterapkan. Untuk melihat keadaan sekarang, pakai `check` |
| `rolled-back` | Sudah dibatalkan |
| `failed-restored` | Gagal, dan keadaan sebelumnya sudah dipulihkan |
| `abandoned` | Ditutup tanpa dibatalkan |
| Yang lain, misalnya `applying` | Terputus. Lihat [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |

**Mengembalikan RTX ke Fedora.** Bisa kapan saja, juga dari entri rescue. Lamanya satu sampai empat menit, lalu restart PC. VM yang memakai RTX tidak bisa menyala sampai Anda menjalankan `setup-vfio` lagi.

```bash
sudo bluevm-host remove-vfio
```

**Mencopot penjaga VM.** Berlaku seketika, tanpa restart, dan VM yang sedang berjalan tetap berjalan. Sesudahnya Anda harus memesan memori VM sendiri dengan `hugepages alloc` sebelum menyalakannya. Memasangnya lagi: `sudo bluevm-host install-hooks`.

```bash
sudo bluevm-host remove-hooks
```

**Membatalkan perubahan paling baru**, apa pun itu. Setelah langkah 7, yang paling baru adalah penjaga VM, bukan penyerahan RTX. Jadi baca daftarnya sebelum menjawab `y`.

```bash
sudo bluevm-host rollback --last
```

**Membatalkan perubahan tertentu.** Ganti `TXID` dengan nomor dari riwayat. Kalau muncul **Roll back the later one first.**, batalkan dulu perubahan yang lebih baru.

```bash
sudo bluevm-host rollback TXID
```

## setup-iommu: tidak perlu di PC ini

VM membutuhkan IOMMU, fitur prosesor yang memagari perangkat milik VM. Di PC AMD ini IOMMU sudah menyala dari BIOS. Kalau Anda menjalankan `sudo bluevm-host setup-iommu`, jawabannya hanya **Nothing to do.** (tidak ada yang perlu dilakukan). Perintah itu untuk PC Intel, atau untuk PC yang IOMMU-nya dimatikan lewat pengaturan boot.

Kalau suatu hari `check` menulis **[Error] IOMMU**, misalnya setelah BIOS di-reset, nyalakan lagi di BIOS. Letaknya ada di [Tahap 5 panduan dual boot](PANDUAN-DUALBOOT.md#tahap-5-pengaturan-bios-untuk-bluevm).

## Kalau ada masalah

Kalau masalahnya tidak ada di sini, kabari Claude. Sertakan hasil `sudo bluevm-host check` dan `sudo bluevm-host history`.

### Arti pesan di akhir perintah

Cukup baca kalimat-kalimat terakhir di layar. Angkanya hanya perlu kalau diminta: jalankan `echo $?` tepat sesudah perintahnya.

| Pesan | Angka | Artinya |
|---|---|---|
| **Applied as …** atau **Nothing to do.** | 0 | Berhasil, atau tidak ada yang perlu diubah |
| **Nothing was changed.** | 3 | Anda tidak menjawab `y` |
| **… has a warning.**, **… failed.** | 4, 5 | `check` menemukan peringatan (4) atau error (5) |
| **The previous state was restored.** | 6 | Gagal atau dibatalkan, dan PC sudah seperti semula. Perintahnya boleh diulang |
| **Finish with these commands:** | 7 | Pemulihannya belum lengkap. Lihat [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai) |
| **Refused** | 8 | Ditolak, tidak ada yang berubah. Ikuti **How to fix:** |
| **Needs root** | 9 | Kata `sudo` belum ditulis |
| **… nothing was changed.** | 10, 11 | Keadaan PC berubah saat Anda membaca daftarnya, atau `bluevm-host` lain masih bekerja. Ulangi perintahnya |

### Layar tetap gelap setelah setup-vfio

1. Periksa kabel dan input monitor. Fedora hanya tampil lewat port HDMI **motherboard**, di dekat port USB, bukan lewat port di RTX.
2. Kerjakan [langkah 4](#langkah-4-siapkan-jalan-kembali). Kalau menunya tidak muncul, lihat [Membuka menu GRUB](#membuka-menu-grub).

Kalau sesudah `setup-vfio` sudah ada perubahan lain, misalnya penjaga VM, pakai perintah ini di entri rescue, bukan `rollback --last`:

```bash
sudo bluevm-host remove-vfio
```

Selama PC menyala lewat entri rescue, `check` menulis **Early binding did not take effect** dan menyuruh kembali ke entri biasa. Abaikan sampai Anda selesai.

**Entri rescue juga gelap, atau logo ASRock pun tidak tampil.** Mungkin pengaturan BIOS kembali ke awal, sehingga gambar keluar lewat RTX. Matikan PC, sambungkan monitor ke RTX, nyalakan, dan tekan **Del** berulang kali. Di BIOS, kembalikan **Primary Video Adaptor** ke `Int Graphics (IGD)` seperti di [Tahap 5 panduan dual boot](PANDUAN-DUALBOOT.md#tahap-5-pengaturan-bios-untuk-bluevm), lalu pindahkan monitor ke HDMI motherboard lagi.

Kalau Anda pernah mengatur SSH (masuk dari komputer lain), perintahnya juga bisa dijalankan dari sana. Pakai `sudo`, bukan `pkexec`.

### Membuka menu GRUB

Setelah langkah 3 menunya selalu muncul. Kalau tidak, begitu logo ASRock tampil, tekan **F4** berulang kali sampai menunya muncul. Atau tekan **Esc**, satu kali saja. Kalau yang muncul `grub>`, ketik `normal`, tekan **Enter**, lalu segera tekan tombol panah supaya menunya tidak hilang lagi.

Menu itu juga muncul sendiri kalau sebelumnya Fedora tidak sampai ke desktop.

### Muncul KERNEL PANIC!

Layarnya bertuliskan **KERNEL PANIC!** dengan kotak QR besar. Ini bisa terjadi kalau PC dimatikan paksa sesaat setelah file boot diubah. Tekan tombol reset, lalu pilih baris `0-rescue`. Setelah desktop muncul, restart lewat menu Fedora tanpa memilih apa pun. Di VM percobaan, entri yang biasa sesudah itu menyala lagi.

Kalau di PC Anda tidak, masuk lagi lewat entri rescue, buat ulang file boot dengan perintah ini (beberapa menit), lalu restart:

```bash
sudo dracut --regenerate-all --force
```

### Tidak ada VM yang mau menyala

Kalau semua VM ditolak sejak penjaga VM dipasang, atau pesannya memuat `/etc/libvirt/hooks/qemu.d/bluevm: Permission denied`, copot penjaganya dengan `sudo bluevm-host remove-hooks`. Kalau perintah itu gagal, hapus filenya langsung:

```bash
sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm
```

Keduanya berlaku seketika, tanpa restart. Pesan memori VM dengan `hugepages alloc`, lalu nyalakan VM seperti biasa. Jangan mematikan SELinux, pengaman Fedora yang mungkin disebut di pesannya.

### Satu VM ditolak

Baca bagian pesan sesudah **blueVM hook:**. Di jendela blueVM, pesannya ada di bawah **Details**.

| Pesannya memuat | Yang perlu dilakukan |
|---|---|
| **free memory**, **The memory ran out**, atau **Choose a profile with less memory** | Memori kurang. Lihat [Memori untuk VM](#memori-untuk-vm) |
| **is driven by the host driver** | RTX masih dipakai Fedora. Jalankan `sudo bluevm-host check` dan ikuti **How to fix:**; biasanya cukup restart ke entri biasa |
| **must be manually detached from the host** | Sama seperti di atas. Jangan melepas kartunya sendiri dengan perintah lain; desktop bisa membeku |
| **must stay with the host** | VM itu meminta layar, SSD, atau keyboard yang dipakai Fedora. Keluarkan perangkat itu dari VM |
| **unable to map backing store for guest RAM** | Memori VM belum disiapkan, biasanya karena penjaga VM belum dipasang. Kerjakan [langkah 7](#langkah-7-pasang-penjaga-vm) |
| **Timeout was reached** sesaat setelah `install-hooks` | Nyalakan VM sekali lagi |

### Ada perubahan yang belum selesai

Pesannya **Unfinished change …** atau **… is not finished.** Artinya satu perubahan terputus, misalnya karena listrik padam. Selama itu belum dibereskan, `bluevm-host` menolak perubahan lain.

1. Kalau `bluevm-host` masih berjalan di jendela Terminal lain, tunggu sampai selesai.
2. Batalkan perubahan yang terputus:

   ```bash
   sudo bluevm-host rollback --last
   ```

   Kalau ini ditolak, jalankan perintah `rollback` yang tertulis di baris **How to fix:**.
3. Restart kalau diminta, lalu ulangi perintah yang terputus tadi.

**Pembatalannya juga gagal.** Kalau muncul **Finish with these commands:** (selesaikan dengan perintah ini), jangan restart dulu. Salin perintah-perintah di bawahnya, dan jalankan satu per satu sampai yang terakhir.

**Sudah diperbaiki sendiri, tetapi rollback tetap ditolak.** Tutup catatannya. Ambil `TXID` dari `sudo bluevm-host history`:

```bash
sudo bluevm-host rollback TXID --abandon
```

Ini hanya menutup catatan supaya perubahan lain bisa jalan lagi. Tidak ada yang dibatalkan. Kalau yang terputus adalah `setup-vfio`, jalankan `sudo bluevm-host remove-vfio` sesudahnya.

## Pembaruan Fedora dan blueVM

**Fedora memperbarui kernel (inti Fedora).** Tidak perlu persiapan. Kernel baru otomatis memakai pengaturan RTX yang sama. Kalau saat itu ada perubahan yang terputus, bereskan seperti di [Ada perubahan yang belum selesai](#ada-perubahan-yang-belum-selesai). File boot kernel yang baru ikut dibuat ulang, jadi lamanya beberapa menit.

**Update dan `bluevm-host` tidak bisa bersamaan.** Kalau muncul **installing updates; wait until it finishes**, tunggu update-nya selesai, lalu ulangi perintahnya. Update yang dimulai saat `bluevm-host` bekerja langsung gagal; ulangi sesudahnya. Selama itu PC juga menolak restart.

**Ada paket blueVM yang lebih baru.** Pasang seperti [langkah 1](#langkah-1-pasang-bluevm). Kalau `dnf` menjawab **Nothing to do**, nomor versinya sama, jadi pakai perintah di bawah. Sesudahnya jalankan `sudo bluevm-host install-hooks` lagi, karena penjaga VM adalah salinan dari paketnya.

```bash
sudo dnf reinstall ~/bluevm-paket/virt-manager-*.noarch.rpm
```

**Fedora naik versi, misalnya ke 46.** Paket virt-manager dari Fedora terpasang lagi. Pasang paket blueVM untuk versi baru itu.

### Sampai kapan entri rescue melindungi

Entri rescue memakai kernel dari hari Fedora dipasang. Fedora hanya menyimpan tiga kernel. Setelah kernel lama itu terhapus, paling cepat pada pembaruan kernel ketiga, entri rescue berhenti di layar teks **emergency mode** dan tidak bisa dipakai lagi. `check` belum memberi tahu hal ini.

Jadi ulangi [langkah 3](#langkah-3-coba-entri-rescue) setiap kali Anda akan menjalankan `setup-vfio` lagi. Tanpa restart, Anda bisa memeriksanya begini:

```bash
file /boot/vmlinuz-0-rescue-* | grep -o "version [^ ]*"; ls /lib/modules
```

Versi di baris pertama harus muncul lagi di baris-baris berikutnya. Kalau tidak, jangan jalankan `setup-vfio` dan kabari Claude.

Di PC tanpa entri rescue, `setup-vfio` membiarkan satu kernel lama tanpa perubahan sebagai gantinya, kalau ada. Itu juga hanya berlaku sampai Fedora menghapus kernel tersebut.

### Salinan cadangan

Catatan dan salinan ada di `/var/lib/bluevm`. Untuk setiap kernel, `setup-vfio` menyimpan satu salinan file boot, di PC ini sekitar 160 MB. Isinya driver dan sebagian pengaturan PC. Hanya administrator yang bisa membacanya; jangan membagikannya. `sudo du -sh /var/lib/bluevm` menampilkan ukuran semuanya.

Salinan dihapus otomatis setelah perubahannya dibatalkan, dan salinan lama dihapus setelah ada yang lebih baru. Hanya salinan dari perubahan berstatus `abandoned` yang tinggal. Kalau PC sudah berjalan baik, hapus dengan mengganti `TXID`:

```bash
sudo rm -r /var/lib/bluevm/transactions/TXID/initramfs
```

Jangan menghapus salinan dari perubahan berstatus `applied`, karena `rollback` membutuhkannya.

## Sebelum blueVM dicopot

Kerjakan ini juga sebelum kembali ke paket virt-manager dari Fedora. Tanpa langkah 1 sampai 3, RTX tetap terkunci untuk VM dan penjaga VM tetap bekerja walaupun blueVM sudah tidak ada.

1. Matikan semua VM. Jalankan `sudo bluevm-host remove-hooks`, lalu `sudo bluevm-host remove-vfio`.
2. Lihat `sudo bluevm-host history`. Kalau ada baris `setup-iommu` berstatus `applied`, batalkan dengan `sudo bluevm-host rollback TXID`.
3. Restart PC.
4. Pasang paket Fedora lagi. Jawab `y`. Kata **Downgrading** normal di sini.

   ```bash
   sudo dnf distro-sync virt-manager virt-manager-common
   ```

5. Hapus catatan dan salinannya. Sesudah ini tidak ada yang bisa dibatalkan dengan `rollback`.

   ```bash
   sudo rm -rf /var/lib/bluevm /run/bluevm /var/log/bluevm-host.log
   ```

VM dan isinya tidak ikut terhapus.

## Menghapus blueVM dengan tangan (Removing blueVM by hand)

Pakai bagian ini hanya kalau `bluevm-host` sudah tidak ada atau selalu gagal.

1. Hapus penjaga VM. Ini berlaku seketika. Folder kosong yang tersisa tidak mengganggu.

   ```bash
   sudo rm -f /etc/libvirt/hooks/qemu.d/bluevm
   ```

2. Batalkan penyerahan RTX. Ini butuh beberapa menit.

   ```bash
   sudo rm -f /etc/modprobe.d/bluevm-vfio.conf /etc/dracut.conf.d/bluevm-vfio.conf && sudo dracut --regenerate-all --force
   ```

3. Hanya kalau `setup-iommu` pernah mengubah sesuatu: kembalikan pengaturan boot dengan [lampiran](#lampiran-membatalkan-setup-iommu-dengan-tangan).
4. Restart PC, lalu periksa RTX. Di bawah kartu grafisnya harus tertulis **Kernel driver in use: nouveau**, driver bawaan Fedora.

   ```bash
   lspci -nnk -s 01:00
   ```

5. Hapus catatan dan salinannya dengan perintah di langkah 5 [Sebelum blueVM dicopot](#sebelum-bluevm-dicopot).

## Lampiran: membatalkan setup-iommu dengan tangan

PC ini tidak membutuhkannya. Selama `bluevm-host` masih ada, `sudo bluevm-host history TXID` menampilkan perintah yang tepat di baris **Undo by hand:**. Tanpa itu, cari di tabel ini apa yang dulu ditambah (**Added:**) dan apa yang dihapus atau diganti (**Removed:**, **Replaced:**).

| Ditambah | Dihapus atau diganti | Perintah untuk membatalkannya |
|---|---|---|
| – | `amd_iommu=off` | `sudo grubby --update-kernel=ALL --args="amd_iommu=off"` |
| – | `iommu=off` | `sudo grubby --update-kernel=ALL --args="iommu=off"` |
| – | `amd_iommu=off iommu=off` | `sudo grubby --update-kernel=ALL --args="amd_iommu=off iommu=off"` |
| `iommu=pt` | – | `sudo grubby --update-kernel=ALL --remove-args="iommu=pt"` |
| `iommu=pt` | `amd_iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="amd_iommu=off"` |
| `iommu=pt` | `iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="iommu=off"` |
| `iommu=pt` | `amd_iommu=off iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="amd_iommu=off iommu=off"` |
| `intel_iommu=on` | – | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on"` |
| `intel_iommu=on` | `iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="iommu=off"` |
| `intel_iommu=on` | `intel_iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="intel_iommu=off"` |
| `intel_iommu=on` | `iommu=off intel_iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="iommu=off intel_iommu=off"` |
| `intel_iommu=on,igfx_off` | `intel_iommu=igfx_off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off" --args="intel_iommu=igfx_off"` |
| `intel_iommu=on,igfx_off` | `iommu=off intel_iommu=igfx_off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off" --args="iommu=off intel_iommu=igfx_off"` |
| `intel_iommu=on iommu=pt` | – | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt"` |
| `intel_iommu=on iommu=pt` | `iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="iommu=off"` |
| `intel_iommu=on iommu=pt` | `intel_iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="intel_iommu=off"` |
| `intel_iommu=on iommu=pt` | `iommu=off intel_iommu=off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="iommu=off intel_iommu=off"` |
| `intel_iommu=on,igfx_off iommu=pt` | `intel_iommu=igfx_off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off iommu=pt" --args="intel_iommu=igfx_off"` |
| `intel_iommu=on,igfx_off iommu=pt` | `iommu=off intel_iommu=igfx_off` | `sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off iommu=pt" --args="iommu=off intel_iommu=igfx_off"` |

Sesudah perintah `grubby`, jalankan ini dan restart PC:

```bash
sudo restorecon /etc/default/grub /etc/kernel/cmdline
```
