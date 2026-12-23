# Membuat VM Windows 11

**Desktop Fedora membeku?** Langsung ke [Desktop Fedora berhenti merespons](#desktop-fedora-berhenti-merespons).

Panduan ini melanjutkan [Menyiapkan Fedora untuk VM Windows](BLUEVM-HOST.md). Dengan panduan ini Anda bisa:

- membuat VM Windows 11 yang memakai RTX 3070 Ti (VM adalah komputer yang berjalan di dalam Fedora);
- memasang Windows, driver, dan update di VM itu;
- mengulang dari awal, atau menghapus VM itu.

Kerjakan langkah A sampai F dari atas ke bawah. Bagian sesudahnya dibaca saat perlu.

Jendela blueVM sudah dicoba di VM percobaan dengan Fedora 45, tetapi tanpa Windows dan tanpa RTX asli. Pemasang Windows dari file ISO Anda sudah dilihat sampai halaman lisensi. **Selebihnya belum diuji di PC asli**, jadi layar Anda bisa berbeda dari panduan ini. Kalau itu terjadi, berhenti dulu, foto layarnya, dan tanya Claude.

**Siapkan dulu:**

- [Langkah 1 sampai 7](BLUEVM-HOST.md#langkah-demi-langkah) di panduan Menyiapkan Fedora sudah selesai, dan kabel DisplayPort sudah terpasang seperti di [langkah 8](BLUEVM-HOST.md#langkah-8-sambungkan-displayport-lalu-buat-vm). Monitor tetap di input HDMI.
- Dua file ISO (isi DVD) di folder **Downloads**: `Windows11_Client_x64_en-us_26300_9457.iso` dan `virtio-win-0.1.302.iso`. Biarkan di sana dengan nama yang sama sampai tahap [Finalize](#finalize) selesai. Tanpa kedua file itu VM tidak mau menyala.
- Ruang kosong paling sedikit 91 GB di SSD Fedora, untuk disk Windows 70 GB. Cara melihatnya ada di bawah.
- Internet, akun Microsoft, dan lisensi Windows 11 untuk VM ini. Satu lisensi berlaku untuk satu pemasangan, jadi lisensi Windows lain di PC ini tidak ikut berlaku di VM.
- Waktu luang beberapa jam. Sebagian besar Anda hanya menunggu.
- Panduan ini terbuka juga di HP.

**Melihat ruang kosong.** Jalankan perintah ini di Terminal. Perintah ini hanya membaca, tanpa password.

```bash
df -h /
```

Lihat angka di bawah **Avail**, misalnya `95G`. Kalau kurang dari `91G`, minta Claude membersihkan berkas kerjanya dulu.

Disk 70 GB cukup untuk Windows, driver, update, dan beberapa aplikasi. Game besar tidak muat. Ukurannya tidak bisa diubah lagi nanti lewat blueVM.

## Menyiapkan GPU untuk VM (Prepare the GPU for the VM)

Sebelum VM bisa menyala, RTX 3070 Ti (di layar disebut **GPU**, kartu grafis) harus diserahkan ke VM. Artinya, sejak PC dinyalakan kartu itu dipegang **vfio-pci**, driver yang menyimpannya untuk VM, dan Fedora tidak bisa memakainya lagi. Yang mengerjakannya adalah perintah `sudo bluevm-host setup-vfio`, lalu satu kali restart.

Ikuti [langkah 3 sampai 6 di Menyiapkan Fedora](BLUEVM-HOST.md#langkah-3-coba-entri-rescue); cara membatalkannya juga ada di sana. Untuk pertama kali, kerjakan bersama Claude dengan [daftar periksanya](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host) (berbahasa Inggris), dan hanya setelah entri rescue, jalan cadangan untuk masuk ke Fedora, berhasil dicoba.

Kabel DisplayPort dari RTX ke monitor baru dipasang sesudah itu. Sebelumnya Fedora mengira ada dua layar, dan jendela bisa hilang di layar yang tidak terlihat.

Kalau blueVM menulis **The host driver nouveau uses …** (driver Fedora masih memakai kartu ini), ada tiga kemungkinan: langkah itu belum dikerjakan, PC belum di-restart, atau PC menyala lewat entri rescue.

## Langkah A: Buat VM

Langkah ini hanya membuat VM, belum menyalakannya. Di setiap halaman, **Forward** berarti maju dan **Back** berarti kembali.

1. Tekan tombol **Windows**, ketik `virtual`, lalu buka **Virtual Machine Manager**. Masukkan password Fedora Anda dalam 30 detik. Kalau terlambat, muncul **Timeout was reached** (waktunya habis): klik dua kali baris **QEMU/KVM** dan coba lagi.
2. Klik baris **QEMU/KVM**, lalu pilih menu **blueVM > New Windows VM...**. Terbuka jendela dengan lima halaman.
3. **Step 1 of 5: Host check** (pemeriksaan PC). Tunggu tulisan **blueVM can create the VM on this host.** (VM bisa dibuat di PC ini), lalu klik **Forward**. Kalau yang muncul **blueVM cannot continue because of this:**, foto layarnya dan tanya Claude.
4. **Step 2 of 5: Name, memory and CPU** (nama, memori, prosesor). Pilih **Balanced: 16 GiB for Windows**: Windows mendapat 16 GB memori, dan Fedora menyimpan sisanya, hampir 15 GB. Biarkan yang lain, juga namanya: panduan ini memakai nama `win11-nvidia`. Klik **Forward**.
5. **Step 3 of 5: Windows files and disk** (file dan disk Windows).
   - Di **Windows 11 ISO:** klik **Browse...**, pilih `Windows11_Client_x64_en-us_26300_9457.iso` di **Downloads**, lalu klik **Open** (buka).
   - Di **virtio-win ISO:** lakukan hal yang sama dengan `virtio-win-0.1.302.iso`. Isinya driver, program yang mengenalkan perangkat VM ke Windows.
   - Biarkan **Create a new disk in a storage pool** terpilih. Disk Windows menjadi satu file di SSD Fedora, yang membesar saat Windows mengisinya.
   - Di **Size in GiB:** ketik `70`.

   > **Jangan pernah memilih SSD 512 GB untuk VM,** di sini ataupun nanti. Isinya bisa tertimpa, dan penjaga VM (pengaman dari langkah 7 di Menyiapkan Fedora) tidak melindunginya.

   Klik **Forward**. Kalau muncul **Choose at most … GiB** (pilih paling banyak … GiB), ruang kosongnya kurang untuk 70. Ketik angka yang disebut di situ. Kalau angka itu di bawah `64`, ukuran terkecil untuk Windows 11, klik **Cancel** dan minta Claude mengosongkan ruang dulu. Jangan mencentang **I understand that this disk can grow until it fills this computer's storage**: kalau SSD penuh, Fedora dan VM tidak bisa bekerja dengan benar.
6. **Step 4 of 5: GPU and display** (kartu grafis dan layar). Harus tertulis **Every function of this GPU is bound to vfio-pci: the VM can take it.** (RTX siap untuk VM). Kalau tidak, lihat [Menyiapkan GPU untuk VM](#menyiapkan-gpu-untuk-vm-prepare-the-gpu-for-the-vm). Biarkan **Looking Glass: Windows in a window on this desktop** terpilih, lalu klik **Forward**.
7. **Step 5 of 5: Summary** (ringkasan). Periksa dua baris ini; ukuran disknya harus sama dengan yang Anda ketik. Kalau berbeda, klik **Back** dan perbaiki pilihannya.

   ```text
   GPU: GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0, with its audio function 0000:01:00.1.
   Disk: a new 70 GiB qcow2 volume 'win11-nvidia.qcow2' in pool 'default'. It grows as Windows writes.
   ```

8. Gulir sedikit ke bawah di halaman yang sama, lalu klik **Fix Permissions...** (perbaiki izin). Biarkan **Don't ask about these folders again** kosong, lalu klik **OK**. Tanpa ini VM tidak bisa membaca kedua file ISO, karena folder Home Anda tertutup. Sesudah ini VM boleh melewati folder itu, tetapi tetap tidak bisa melihat daftar isinya. Cara membatalkannya ada di [Izin folder Home](#izin-folder-home). Kalau tombolnya tidak ada, izinnya sudah cukup.
9. Klik **Create** (buat), lalu **OK**. Setelah selesai, tab **Setup** (penyiapan) terbuka.

Peringatan **The host has 0 bytes free in huge pages …** normal, di halaman ini dan setiap kali VM dinyalakan. Penjaga VM baru menyisihkan memorinya saat VM menyala.

**Membaca tab Setup.** Di kiri ada enam tahap: **Now** berarti sekarang, **Done** selesai, dan **Later** nanti, jadi belum bisa dicentang. Di kanan ada langkah-langkah tahap itu. Anda sendiri yang mencentangnya, setiap kali satu selesai. Untuk membuka tab ini lagi kapan saja, klik baris **QEMU/KVM**, lalu menu **blueVM > Continue Setup...**.

## Langkah B: Nyalakan VM

Baca langkah ini sampai habis dulu: di nomor 4 waktunya hanya beberapa detik.

1. Buka bagian [Desktop Fedora berhenti merespons](#desktop-fedora-berhenti-merespons). Catat nama pengguna Anda seperti yang diminta di sana, lalu foto petunjuknya dengan HP.
2. Simpan pekerjaan Anda dan tutup aplikasi lain, terutama browser. Selama VM menyala, 16 GB memori hanya untuk Windows.
3. Di tab **Setup**, klik **Start Windows Installation...** (mulai pemasangan Windows). Muncul pertanyaan **Start 'win11-nvidia' and give it the NVIDIA GPU?** (nyalakan VM dan beri RTX?). Kalau di situ tertulis **The start needs … GiB of free memory** (memori bebas kurang), klik **Cancel** dan tutup aplikasi lain dulu. Kalau tidak, klik **OK** dan tunggu. Pertama kali ini bisa lebih dari setengah menit.
4. Jendela VM terbuka, dengan judul **win11-nvidia on QEMU/KVM**. Itulah layar VM. Begitu baris ini muncul, tekan **Enter** satu kali:

   ```text
   Press any key to boot from CD or DVD......
   ```

   Artinya "tekan sembarang tombol", tetapi di VM ini hanya **Enter** yang berfungsi. Baris itu hilang setelah tiga sampai lima detik.
5. Kira-kira sepuluh detik kemudian muncul jendela **Windows 11 Setup** dengan latar ungu. Kembali ke jendela blueVM, dan di tab **Setup** centang **Windows Setup started from the DVD** (pemasang Windows sudah mulai).

**Baris itu terlewat?** Muncul tulisan **BdsDxe: No bootable option or device was found**, atau menu biru **Please select boot device**. Tidak ada yang rusak. Di tab **Setup**, klik **Force Off...** (matikan paksa), lalu **OK**. Setelah tertulis **The VM is shut off.** (VM mati), klik **Start VM...**, lalu **OK**, dan siapkan jari di **Enter**.

**Jendela VM hitam terus, tanpa tulisan?** Lihat [Windows tidak menampilkan gambar](#windows-tidak-menampilkan-gambar).

**Muncul Allow inhibiting shortcuts?** Desktop Fedora bertanya apakah jendela VM boleh menerima tombol pintas, misalnya tombol **Windows**. Klik **Allow** (izinkan).

**Mouse tidak bisa keluar dari jendela VM?** Itu normal setelah Anda mengeklik di dalamnya. Tekan **Ctrl** kiri dan **Alt** kiri bersamaan untuk melepasnya, lalu gerakkan mouse keluar dari jendela itu. Tombol **Windows** sekarang menampilkan semua jendela yang terbuka di Fedora.

### Layar mana yang menampilkan Windows

Selama pemasangan Anda bekerja di jendela VM pada desktop Fedora. Keyboard dan mouse selalu lewat jendela itu, juga waktu Anda melihat input DisplayPort. Kalau monitor pindah sendiri ke DisplayPort, pilih lagi input HDMI dengan tombol di monitor. Tabel ini belum diuji di PC asli:

| Kapan | Jendela VM di Fedora (input HDMI) | Input DisplayPort |
|---|---|---|
| VM baru menyala | **Press any key…** | Mungkin tulisan yang sama |
| Memasang Windows | Pemasang Windows | Biasanya kosong |
| Setelah driver NVIDIA terpasang | Windows dengan taskbar | Layar kedua Windows, biasanya tanpa jendela |
| Setelah **Finalize** | Tidak ada gambar | Windows |

## Langkah C: Pasang Windows

Kerjakan di jendela VM. Kalau mouse tidak bergerak di sana, pakai keyboard: **Tab** untuk pindah, **Spasi** untuk mencentang, **Enter** untuk menekan tombol.

1. **Select language settings** (bahasa): klik **Next**.
2. **Select keyboard settings** (keyboard): biarkan **US**, klik **Next**.
3. **Select setup option**: biarkan **Install Windows 11** terpilih. Centang **I agree everything will be deleted including files, apps, and settings** (saya setuju semuanya dihapus), lalu klik **Next**. Yang dimaksud hanya disk VM yang masih kosong, bukan SSD di PC Anda.
4. **Product key**: ketik kunci produk Windows Anda. Kalau tidak punya, klik **I don't have a product key** di kiri bawah untuk melanjutkan. Lisensinya tetap urusan Anda.
5. **Select Image** (pilih edisi): pilih edisi yang sesuai dengan lisensi Anda, misalnya **Windows 11 Home** atau **Windows 11 Pro**. Jangan yang namanya berakhiran **N**, karena edisi itu tanpa pemutar media. Klik **Next**.
6. **Applicable notices and license terms** (syarat lisensi): **Accept** berarti Anda menyetujui syarat dari Microsoft. **Decline** berarti menolak, dan Windows tidak dipasang. Keputusannya milik Anda.

Halaman nomor 7 sampai 11 belum pernah dicoba. Namanya diambil dari file ISO Anda. Kalau yang Anda lihat berbeda, foto dan tanya Claude.

7. **Select location to install Windows 11** (pilih tempat memasang): daftarnya kosong, karena Windows belum mengenal disk VM. Klik **Load Driver** (muat driver).
8. **Install driver to show hardware**: klik **Browse** (cari). Buka drive DVD bernama `virtio-win-0.1.302`, lalu folder `viostor`, `w11`, dan `amd64`. Klik **OK**, lalu **Install** (pasang). Sekarang ada satu disk kosong sekitar 70 GB di daftar.
9. Ulangi nomor 7 dan 8 dengan folder `NetKVM`, `w11`, dan `amd64`. Ini driver jaringan, supaya Windows bisa memakai internet. Daftar disknya tidak berubah.
10. Pilih disk kosong itu, lalu klik **Next**.
11. **Ready to install** (siap memasang): klik **Install**.

Di tab **Setup**, centang **The disk appeared after loading the storage driver** (disknya muncul setelah drivernya dimuat).

Windows lalu menyalin file dan restart beberapa kali. Di PC biasa itu 20 sampai 40 menit; di VM bisa berbeda. Layarnya bisa hitam beberapa saat. Jangan mengeklik **Force Off...** dan jangan mematikan PC. Kalau baris **Press any key to boot from CD or DVD** muncul lagi, jangan tekan apa pun.

## Langkah D: Jawab pertanyaan pertama Windows

Urutan pertanyaannya bisa berbeda.

1. Pilih negara, lalu **Yes**. Pilih keyboard **US**, lalu **Yes**. Untuk keyboard kedua, klik **Skip** (lewati).
2. **Let's connect you to a network** (sambungkan ke jaringan): biasanya Windows sudah tersambung sendiri. Kalau tidak, klik **Install driver**, buka drive `virtio-win-0.1.302`, lalu folder `NetKVM`, `w11`, dan `amd64`.
3. Kalau syarat lisensi muncul lagi, klik **Accept** kalau Anda setuju.
4. **Let's name your device** (beri nama): ketik nama, atau klik **Skip**.
5. **How would you like to set up this device?**: pilih **Set up for personal use** (pemakaian pribadi). Masuk dengan akun Microsoft Anda, lalu buat PIN.
6. Pengaturan privasi: pilih sesuka Anda. Kalau Windows menawarkan data dari PC lama, pilih **Set up as new PC**. Tawaran lain boleh dilewati.

Setelah desktop Windows muncul, centang **Windows finished installing and shows the desktop** (Windows selesai dipasang). Tahap **Install Windows** menjadi **Done**, dan tahap berikutnya menjadi **Now**.

## Langkah E: Pasang driver dan update

Kerjakan di dalam Windows. Setiap kali satu nomor selesai, centang baris yang sama di tab **Setup**.

1. **Installed the virtio-win guest tools from the virtio-win DVD** (alat bantu VM). Buka **File Explorer**, lalu drive DVD `virtio-win-0.1.302`. Klik dua kali `virtio-win-guest-tools.exe` dan ikuti petunjuknya sampai selesai. Restart Windows.
2. **Installed the official NVIDIA driver** (driver NVIDIA resmi).
   - Di browser Windows, buka https://www.nvidia.com/en-us/geforce/drivers/. Pilih **GeForce RTX 3070 Ti** dan **Windows 11**, lalu unduh dan pasang. Layar bisa berkedip atau hitam sebentar.
   - Restart Windows. Klik kanan **Start**, pilih **Device Manager**, lalu buka **Display adapters**. Harus ada **NVIDIA GeForce RTX 3070 Ti** tanpa tanda seru kuning.
   - Pasang driver ini hanya di Windows. Jangan pernah memasang driver NVIDIA di Fedora.
3. **Installed the Windows updates and restarted Windows** (update Windows). Buka **Settings > Windows Update**, lalu klik **Check for updates**. Pasang semuanya, restart, dan ulangi sampai tidak ada update lagi. Pertama kali bisa 30 sampai 60 menit.

Setelah driver NVIDIA terpasang, Windows juga tampil di input DisplayPort, sebagai layar kedua. Untuk melihatnya, pindahkan input dengan tombol di monitor, lalu kembali lagi ke HDMI. Kalau sesudah itu mouse tidak berfungsi lagi di jendela VM, lihat [Mouse hilang di jendela VM](#mouse-hilang-di-jendela-vm).

## Langkah F: Berhenti di tahap Display

Windows sekarang bisa dipakai di jendela VM. Dua langkah di tahap **Display** meminta **Looking Glass**, program yang menampilkan gambar dari RTX di sebuah jendela Fedora. Program itu belum dipasang, dan panduan ini tidak membahasnya.

Matikan Windows (**Start > Power > Shut down**), lalu kabari Claude bahwa driver NVIDIA sudah terpasang. Sesudah itu ada pemeriksaan RTX yang Anda kerjakan bersama Claude. Tanyakan juga kapan Looking Glass bisa dipasang.

Sampai saat itu:

- Jangan mencentang kedua langkah di tahap **Display**. Kalau dicentang, blueVM mengira layarnya sudah siap dan membuka jalan ke tahap **Finalize**, padahal tahap itu mematikan gambar di jendela VM.
- Biarkan kedua file ISO di **Downloads**.
- Pakai Windows lewat jendela VM: browser, dokumen, dan program biasa. Gambarnya tidak secepat RTX, jadi jendela ini belum cocok untuk game.
- Abaikan baris **Looking Glass client: SPICE at …** di tab **Setup**.

## Memakai Windows

**Menyalakan.** Buka Virtual Machine Manager, klik baris **QEMU/KVM**, lalu pilih menu **blueVM > Continue Setup...**. Klik **Start VM...**, lalu **OK**. Selalu pakai tombol ini: tombol ▶ di Virtual Machine Manager melewati pemeriksaan blueVM.

**Membuka jendelanya lagi.** Menutup jendela VM tidak mematikan Windows. Klik **Open Console** (buka layar VM) untuk menampilkannya lagi.

**Mematikan.** Di Windows, pilih **Start > Power > Shut down**. Tunggu sampai tab **Setup** menulis **The VM is shut off.** Lakukan ini setiap kali sebelum PC tidur, di-restart, atau dimatikan.

**Windows sendiri macet.** Tunggu beberapa menit. Kalau tetap macet, klik **Force Off...**, lalu **OK**. Ini sama dengan mencabut kabel dayanya: pekerjaan yang belum disimpan di Windows hilang.

**Pasang hanya program yang Anda percaya.** Looking Glass versi B7, yang akan dipakai untuk layarnya, punya celah keamanan. Program jahat di Windows ini mungkin bisa menjangkau akun Fedora Anda lewat celah itu.

## Tahap yang tersisa di tab Setup

Bagian ini untuk nanti, setelah Looking Glass terpasang bersama Claude.

| Tahap | Isinya | Cara menjawab |
|---|---|---|
| **Display** (layar) | Looking Glass terpasang di Windows, dan gambar Windows tampil di Fedora | Centang |
| **Security** (keamanan) | Empat pengaman Windows: **Secure Boot**, **TPM 2.0**, **Virtualization-based security**, **Memory integrity**. Tempat melihatnya tertulis di bawah setiap baris | **On** (hidup), **Off** (mati), atau **Unknown** (tidak tahu). Kalau ada yang **Off**, tanya Claude |
| **Finalize** (penyelesaian) | Melepas perangkat yang hanya dipakai saat memasang Windows | Tombol [**Finalize...**](#finalize) |
| **Testing** (pengujian) | Gambar, keyboard dan mouse, suara, internet, salin-tempel, satu program 3D, restart, dan mematikan lalu menyalakan | **Works** (berfungsi), **Does not work** (tidak), atau **Not tested** (belum dicoba) |

Kalau semuanya beres, tab itu menulis **Setup finished. Everything you checked was reported working.** (selesai; semua yang Anda periksa berfungsi).

**Yang diketahui blueVM.** blueVM tahu apakah VM menyala dan perangkat apa yang terpasang di VM. Ia tidak bisa melihat ke dalam Windows. Karena itu tertulis **blueVM did not check anything inside Windows; these are your answers.** (semua ini jawaban Anda). Centang hanya yang sudah Anda lihat sendiri. Kalau salah, klik lagi untuk menghapus centangnya.

### Finalize

Tombol **Finalize...** baru muncul setelah tahap sebelumnya selesai. Ia mengubah dua hal:

- Kedua DVD dilepas dari VM. Sesudah itu file ISO boleh dipindah atau dihapus.
- Layar sementara untuk pemasangan dimatikan. **Jendela VM lalu tidak punya gambar, keyboard, dan mouse.** Windows hanya tampil di Looking Glass dan di input DisplayPort.

Jadi tekan tombol ini hanya kalau gambar, keyboard, dan mouse sudah berfungsi di Looking Glass.

1. Buka https://aka.ms/myrecoverykey di HP dan simpan kunci pemulihan BitLocker (enkripsi disk Windows) kalau ada. Windows mungkin memintanya sesudah perubahan ini; itu belum diuji.
2. Matikan Windows dari menu **Start**.
3. Klik **Finalize...**. Muncul **Change the devices of 'win11-nvidia'?** (ubah perangkat VM?). Klik **OK**.
4. Klik **Start VM...**.

### Restore Setup Display

Kalau setelah Finalize Windows tidak tampil di mana pun, kembalikan layar sementaranya:

1. Matikan Windows. Kalau tidak bisa, klik **Force Off...**, lalu **OK**.
2. Klik **Restore Setup Display...** (kembalikan layar pemasangan), lalu **OK**.
3. Klik **Start VM...**. Jendela VM menampilkan Windows lagi, dengan keyboard dan mouse.

Setelah masalahnya beres, matikan Windows dan klik **Finalize...** lagi. Kedua DVD tidak ikut dikembalikan.

## Kalau ada masalah

- [Desktop Fedora membeku](#desktop-fedora-berhenti-merespons)
- [VM tidak mau menyala](#vm-tidak-mau-menyala)
- [Baris Press any key to boot from CD or DVD terlewat](#langkah-b-nyalakan-vm)
- [Windows tidak menampilkan gambar](#windows-tidak-menampilkan-gambar)
- [Mouse hilang di jendela VM](#mouse-hilang-di-jendela-vm)
- [Muncul The VM is paused](#muncul-the-vm-is-paused)

Kalau tidak ada di sini, foto layarnya dan tanya Claude. Kalau di jendela pesannya ada **Details** (rincian), klik dulu supaya isinya ikut terfoto.

### Desktop Fedora berhenti merespons

**Sebelum VM dinyalakan pertama kali,** cari nama pengguna Fedora Anda dan catat. Perintah ini hanya membaca, dan hasilnya satu kata:

```bash
whoami
```

Kalau layar Fedora gelap atau diam, atau mouse tidak bergerak, kerjakan ini berurutan sampai desktop kembali:

1. Pilih input **HDMI** dengan tombol di monitor. Mungkin monitor pindah sendiri ke DisplayPort waktu VM menyala.
2. Tekan **Ctrl** kiri dan **Alt** kiri bersamaan, lalu tunggu satu menit. Mungkin mouse hanya tertahan di jendela VM, atau PC sedang sibuk menyalakan VM.
3. Tekan **Ctrl+Alt+F3**. Muncul layar hitam yang berakhir dengan **login:**. Ketik nama pengguna Anda dan tekan **Enter**. Ketik password Anda, yang tidak terlihat, dan tekan **Enter**.
4. Ketik perintah ini persis seperti tertulis, lalu tekan **Enter** dan masukkan password sekali lagi:

   ```bash
   sudo virsh -c qemu:///system destroy win11-nvidia
   ```

   Hasil yang benar: **Domain 'win11-nvidia' destroyed**. Perintah ini mematikan VM seketika, seperti mencabut kabel dayanya. VM dan isinya tidak dihapus, walaupun `destroy` berarti "hancurkan". Yang hilang hanya pekerjaan yang belum disimpan di Windows.
5. Tekan **Ctrl+Alt+F2** untuk kembali ke desktop. Kalau tidak muncul, coba **Ctrl+Alt+F1**.
6. Kalau keyboard sama sekali tidak bereaksi, tahan tombol power sampai PC mati, lalu nyalakan lagi. VM tidak ikut menyala.

Kabari Claude sebelum menyalakan VM lagi. blueVM juga menampilkan perintah ini sebelum VM menyala, tetapi tanpa `sudo`. Pakai yang di sini.

### VM tidak mau menyala

Tab **Setup** menampilkan kotak **This keeps the VM from starting:** (ini yang menahan VM). Tidak ada yang rusak. Cari isinya di sini, bereskan, lalu klik tombol Start lagi.

| Yang tertulis | Yang perlu dilakukan |
|---|---|
| **The host driver … uses …** | RTX masih dipakai Fedora. Lihat [Menyiapkan GPU untuk VM](#menyiapkan-gpu-untuk-vm-prepare-the-gpu-for-the-vm) |
| **QEMU runs as user qemu and cannot open …** | VM belum boleh membaca file ISO. Klik **Fix Permissions...** di kotak itu, lalu **OK** |
| **The Windows ISO … is gone.** atau **The virtio-win ISO … is gone.** | File ISO-nya dipindah atau dihapus. Kembalikan ke **Downloads** dengan nama yang sama |
| **The virtual network 'default' is not active.** | Jaringan VM mati. Di Virtual Machine Manager, klik baris **QEMU/KVM**, lalu pilih **Edit > Connection Details**. Di tab **Virtual Networks**, pilih **default** dan klik tombol ▶ di bawah daftar |
| **The start needs … GiB of free memory** | Memori bebas kurang. Tutup aplikasi lain, lalu coba lagi. Kalau tetap kurang, lihat [Memori untuk VM](BLUEVM-HOST.md#memori-untuk-vm) |
| **The VM did not start.** | Klik **Details**. Kalau di sana ada **blueVM hook:**, penjaga VM yang menolak: lihat [VM ditolak](BLUEVM-HOST.md#vm-ditolak) |
| **The connection is not active.** | Klik dua kali baris **QEMU/KVM**, lalu masukkan password dalam 30 detik |

### Windows tidak menampilkan gambar

**Saat VM pertama kali menyala, jendela VM tetap hitam.** Tulisannya mungkin tampil di input DisplayPort.

1. Klik satu kali di dalam jendela VM, supaya keyboard tersambung ke sana.
2. Pindahkan monitor ke input DisplayPort dengan tombol di monitor.
3. Kalau di sana ada tulisan **BdsDxe: …**, tekan **Enter**. Muncul menu biru. Pilih baris **UEFI QEMU DVD-ROM QM00001** dengan tombol panah, lalu tekan **Enter**.
4. Begitu **Press any key to boot from CD or DVD** muncul, tekan **Enter** lagi.

Kalau pemasang Windows tampil di sana, kerjakan langkah C di layar itu, dan kabari Claude. Kalau input DisplayPort juga kosong, kembali ke HDMI, klik **Force Off...**, dan tanya Claude.

**Di tengah pemasangan atau update.** Layar bisa hitam beberapa menit. Tunggu saja. Kalau setelah satu jam tidak berubah, foto layarnya dan tanya Claude.

**Jendela VM menulis Guest is not running.** VM sedang mati. Nyalakan dari tab **Setup**.

**Jendela VM menulis Connecting to graphical console for guest.** Itu normal setelah **Finalize**: jendela VM memang tidak punya gambar lagi. Pakai Looking Glass, atau [Restore Setup Display](#restore-setup-display).

### Mouse hilang di jendela VM

Setelah alat bantu VM dan driver NVIDIA terpasang, penunjuk mouse bisa berada di layar kedua Windows, di input DisplayPort. Cabut kabel DisplayPort dari RTX: Windows lalu hanya punya satu layar, yaitu jendela VM. Cara ini belum diuji di PC asli. Kabari Claude, karena Looking Glass nanti membutuhkan kabel itu.

### Muncul The VM is paused

VM dihentikan sementara. Biasanya SSD Fedora penuh.

1. Kosongkan ruang di Fedora, misalnya hapus unduhan besar dan kosongkan **Trash**. Jangan menghapus kedua file ISO.
2. Di jendela VM, pilih menu **Virtual Machine > Resume** (lanjutkan).

## Mengulang atau menghapus VM

### Mengulang dari awal (Start Over)

Tombol **Start Over...** ada di tab **Setup** selama **Windows finished installing and shows the desktop** belum dicentang. Tombol itu menghapus VM, catatan boot-nya, dan isi TPM-nya (tempat Windows menyimpan kunci). File ISO tidak dihapus.

1. Kalau VM masih menyala, klik **Force Off...**, lalu **OK**.
2. Klik **Start Over...**. Muncul **Delete the VM 'win11-nvidia'?** (hapus VM ini?).
3. Centang **Also delete the disk volume blueVM created: …** (hapus juga file disknya). Isi disk VM itu hilang. Tanpa centang, file lamanya tetap ada dan memakai ruang di SSD.
4. Klik **OK**, lalu mulai lagi dari [langkah A](#langkah-a-buat-vm).

### Menghapus VM yang sudah berisi Windows

> Semua file, program, dan pengaturan di Windows itu hilang dan tidak bisa dikembalikan. Salin dulu yang masih Anda perlukan.

VM, file disknya, catatan boot-nya, dan isi TPM-nya dihapus. Windows lain dan file di Fedora tidak disentuh.

1. Matikan Windows.
2. Di Virtual Machine Manager, klik baris `win11-nvidia`, lalu pilih menu **Edit > Delete**.
3. Biarkan **Delete associated storage files** (hapus juga file disknya) tercentang. Di daftar di bawahnya, hanya `win11-nvidia.qcow2` yang boleh tercentang, bukan kedua file ISO.
4. Klik **Delete**, lalu **Yes**.

### Izin folder Home

**Fix Permissions...** membuat VM boleh melewati folder Home Anda. Batalkan hanya kalau VM sudah tidak memakai file ISO, yaitu setelah **Finalize** atau setelah VM dihapus:

```bash
setfacl -x user:qemu ~
```

Perintah ini tidak meminta password dan tidak perlu restart. Kalau berhasil, tidak muncul tulisan apa pun. Untuk memberi izin lagi, klik **Fix Permissions...** saat blueVM menampilkannya. Tab **Setup** mencatat folder yang diubah di **Folder permissions blueVM changed**.

## Batas versi ini

- Disk Windows selalu berupa file di SSD Fedora. SSD atau partisi lain tidak bisa dipakai.
- Keyboard dan mouse hanya lewat jendela VM, dan nanti Looking Glass. Itu juga berlaku untuk pilihan **Monitor on the NVIDIA card** di halaman 4. Perangkat USB, misalnya flashdisk atau gamepad, belum bisa diserahkan ke VM.
- Nyalakan VM hanya dengan tombol di tab **Setup**. Kalau VM terlanjur dinyalakan pertama kali dengan cara lain, centang dulu langkah yang sudah selesai. Selama belum ada centang, setiap Start dianggap yang pertama, dan catatan boot VM dikosongkan lagi.
- VM bisa dibuat sebelum RTX diserahkan, tetapi baru bisa menyala setelah `setup-vfio` dan restart.
- Beberapa game online menolak berjalan di VM. blueVM tidak mengubah hal itu.
