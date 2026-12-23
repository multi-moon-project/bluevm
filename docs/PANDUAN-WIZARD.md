# Membuat VM Windows 11

**Layar gelap, atau desktop Fedora membeku?** Langsung ke [petunjuk daruratnya](#layar-gelap-atau-desktop-fedora-membeku). Masalah lain ada di [Kalau ada masalah](#kalau-ada-masalah).

Panduan ini melanjutkan [Menyiapkan Fedora untuk VM Windows](BLUEVM-HOST.md). Dengan panduan ini Anda bisa:

- membuat VM Windows 11 yang memakai RTX 3070 Ti (VM adalah komputer yang berjalan di dalam Fedora);
- memasang Windows, update, dan driver (program yang mengenalkan perangkat ke Windows) di VM itu;
- mengulang dari awal, atau menghapus VM itu.

**Hasilnya untuk sekarang:** Windows 11 di sebuah jendela Fedora, untuk browser, dokumen, dan program biasa. Untuk game belum: itu perlu Looking Glass, program yang menampilkan gambar dari RTX di Fedora, yang dipasang nanti bersama Claude. Beberapa game online juga menolak berjalan di VM.

Kerjakan langkah A sampai F dari atas ke bawah. Bagian sesudahnya dibaca saat perlu.

Yang sudah dicoba: jendela blueVM di VM percobaan tanpa RTX asli, dan pemasang Windows sampai halaman lisensi. **Selebihnya belum diuji di PC asli.** Kalau kata-kata di layar Anda sedikit berbeda, lanjutkan saja. Kalau halamannya lain, atau Anda ragu, berhenti dulu dan tanya Claude lewat HP: lampirkan panduan ini, kirim foto layarnya, dan tulis sampai mana Anda, misalnya "langkah C nomor 7".

**Siapkan dulu:**

- [Langkah 1 sampai 7](BLUEVM-HOST.md#langkah-demi-langkah) di Menyiapkan Fedora sudah selesai, dan kabel DisplayPort sudah terpasang seperti di [langkah 8](BLUEVM-HOST.md#langkah-8-sambungkan-displayport-lalu-buat-vm). Monitor tetap di input HDMI.
- Dua file ISO (isi DVD) di folder **Downloads**: `Windows11_Client_x64_en-us_26300_9457.iso` dan `virtio-win-0.1.302.iso`. Biarkan di sana dengan nama yang sama sampai tahap [Finalize](#menyelesaikan-pemasangan-finalize) selesai: tanpa keduanya VM tidak mau menyala.
- Ruang kosong paling sedikit 91 GB di SSD Fedora: 70 GB untuk disk Windows, sisanya supaya Fedora tidak kehabisan ruang.
- Internet, akun Microsoft, dan lisensi Windows 11 untuk VM ini. Lisensi Windows lain di PC ini tidak ikut berlaku di VM.
- Tidur otomatis Fedora mati, supaya PC tidak tidur di tengah pemasangan. Buka **Settings > Power** dan gulir ke **Power Saving**: sakelar **Automatic Suspend** (tidur otomatis) harus mati. Di bawahnya Fedora menyarankan supaya sakelar itu dibiarkan hidup; abaikan saran itu.
- Panduan ini terbuka juga di HP, karena mulai langkah B browser di PC ditutup. Kalau belum, minta tautannya ke Claude.
- Waktu luang beberapa jam; sebagian besar hanya menunggu. Anda boleh berhenti setelah langkah A, D, atau E, asal Windows dimatikan dulu dengan **Start > Power > Shut down**. Langkah B sampai D dikerjakan sekali jalan.

**Melihat ruang kosong.** Jalankan perintah ini di Terminal. Perintah ini hanya membaca, tanpa password.

```bash
df -h /
```

Lihat angka di bawah **Avail** (yang masih kosong), misalnya `95G`. Kalau kurang dari `91G`, tutup Virtual Machine Manager kalau sedang terbuka, lalu minta Claude menghapus file kerja miliknya dulu.

Disk 70 GB cukup untuk Windows, update, dan beberapa aplikasi, tetapi tidak untuk game besar. Ukurannya tidak bisa diubah lagi nanti lewat blueVM.

## Langkah A: Buat VM

Di setiap halaman, **Forward** berarti maju dan **Back** berarti kembali.

1. Tekan tombol **Windows**, ketik `virtual`, lalu buka **Virtual Machine Manager**. Di jendela **Authentication Required** (perlu password), masukkan password Fedora Anda dalam 30 detik. Kalau terlambat, muncul **Timeout was reached** (waktunya habis): klik dua kali baris **QEMU/KVM** dan coba lagi.
2. Klik baris **QEMU/KVM** (layanan Fedora yang menjalankan VM), lalu pilih menu **blueVM > New Windows VM...**. Terbuka jendela dengan lima halaman.
3. **Step 1 of 5: Host check** (pemeriksaan PC). Tunggu tulisan **blueVM can create the VM on this host.** (VM bisa dibuat di PC ini), lalu klik **Forward**. Kalau yang muncul **blueVM cannot continue because of this:**, foto layarnya dan tanya Claude.
4. **Step 2 of 5: Name, memory and CPU** (nama, memori, prosesor). Pilih **Balanced: 16 GiB for Windows** (16 GB memori untuk Windows); sisanya, hampir 15 GB, untuk Fedora. Biarkan yang lain, juga namanya: panduan ini memakai nama `win11-nvidia`. Klik **Forward**.
5. **Step 3 of 5: Windows files and disk** (file dan disk Windows).
   - Di **Windows 11 ISO:** klik **Browse...**, pilih `Windows11_Client_x64_en-us_26300_9457.iso` di **Downloads**, lalu klik **Open** (buka).
   - Di **virtio-win ISO:** lakukan hal yang sama dengan `virtio-win-0.1.302.iso`.
   - Biarkan **Create a new disk in a storage pool** (buat disk baru di tempat penyimpanan Fedora) terpilih. Disk Windows otomatis menjadi satu file di SSD Fedora, yang membesar saat Windows mengisinya.
   - Di **Size in GiB:** hapus angka yang ada, lalu ketik `70`. Anggap saja GiB sama dengan GB.

   > Di halaman ini Anda tidak perlu memilih SSD. **Kalau suatu saat sebuah jendela menawarkan SSD 512 GB untuk VM, jangan dipilih:** isinya bisa tertimpa, dan penjaga VM (pengaman dari langkah 7 di Menyiapkan Fedora) tidak melindunginya.

   Klik **Forward**. Kalau muncul **Choose at most … GiB** (pilih paling banyak … GiB), ruang kosongnya kurang. Klik **OK** di pesan itu, lalu **Cancel** (batal) dan **Yes**. Tutup Virtual Machine Manager, dan juga jendela **QEMU/KVM - blueVM** kalau terbuka. Minta Claude mengosongkan ruang, lalu mulai lagi dari nomor 1, supaya angkanya dibaca ulang. Jangan mencentang **I understand that this disk can grow until it fills this computer's storage** (disk ini bisa membesar sampai memenuhi SSD): kalau SSD penuh, Fedora dan VM tidak bisa bekerja dengan benar.
6. **Step 4 of 5: GPU and display** (kartu grafis dan layar). Harus tertulis **Every function of this GPU is bound to vfio-pci: the VM can take it.** (RTX siap untuk VM). Kalau tidak, lihat [Menyiapkan GPU untuk VM](#menyiapkan-gpu-untuk-vm-prepare-the-gpu-for-the-vm). Biarkan **Looking Glass: Windows in a window on this desktop** (Windows tampil di jendela Fedora) terpilih, walaupun monitor Anda juga tersambung ke RTX. Klik **Forward**.
7. **Step 5 of 5: Summary** (ringkasan). Periksa dua baris ini: kartunya **GeForce RTX 3070 Ti**, dan ukuran disknya sama dengan yang Anda ketik. Kalau berbeda, klik **Back** dan perbaiki pilihannya. Nama filenya boleh berakhir dengan `-2`.

   ```text
   GPU: GA104 [GeForce RTX 3070 Ti] at 0000:01:00.0, with its audio function 0000:01:00.1.
   Disk: a new 70 GiB qcow2 volume 'win11-nvidia.qcow2' in pool 'default'. It grows as Windows writes.
   ```

   Abaikan peringatan **The host has 0 bytes free in huge pages …** di halaman ini. Itu bukan ruang SSD, melainkan memori khusus yang baru disiapkan penjaga VM saat VM menyala.
8. Gulir sedikit ke bawah, lalu klik **Fix Permissions...** (perbaiki izin). Biarkan **Don't ask about these folders again** (jangan tanya lagi) kosong, lalu klik **OK**. Tombolnya hilang: sekarang VM bisa membuka kedua file ISO, tetapi tetap tidak bisa melihat daftar isi folder Home Anda. Cara membatalkannya ada di [Izin folder Home](#izin-folder-home). Kalau tombolnya tidak ada sejak awal, izinnya sudah cukup.
9. Klik **Create** (buat). Muncul **Create the VM 'win11-nvidia'?** (buat VM ini?). Klik **OK**. Setelah selesai, terbuka jendela **QEMU/KVM - blueVM** dengan tab **Setup** (penyiapan).

**Membaca tab Setup.** Di kiri ada enam tahap: **Now** berarti sekarang, **Done** selesai, dan **Later** nanti, jadi belum bisa dicentang. Di kanan ada langkah-langkah tahap itu. blueVM tidak bisa melihat ke dalam Windows, jadi Anda sendiri yang mencentang, segera setelah satu baris benar-benar selesai. Salah centang? Klik sekali lagi untuk menghapusnya. Untuk membuka tab ini lagi, klik baris **QEMU/KVM** di Virtual Machine Manager, lalu menu **blueVM > Continue Setup...**.

## Langkah B: Nyalakan VM

Baca langkah ini sampai habis dulu: di nomor 4 waktunya hanya beberapa detik.

Penyalaan pertama dikerjakan bersama Claude, dengan pemeriksaan singkat sebelum dan sesudahnya. Jadi kabari Claude sebelum nomor 3. (Untuk Claude: bagian D dan F di [daftar periksa](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host).)

1. Catat nama pengguna Fedora Anda, yang diperlukan kalau desktop membeku. Perintah ini menampilkannya, satu kata, tanpa password:

   ```bash
   whoami
   ```

   Lalu foto bagian [Layar gelap atau desktop Fedora membeku](#layar-gelap-atau-desktop-fedora-membeku) dengan HP.
2. Simpan pekerjaan Anda dan tutup aplikasi lain, terutama browser; jendela Claude boleh tetap terbuka. Selama VM menyala, 16 GB memori hanya untuk Windows. Mulai sekarang baca panduan ini di HP.
3. Di tab **Setup**, klik **Start Windows Installation...** (mulai pemasangan Windows). Muncul pertanyaan **Start 'win11-nvidia' and give it the NVIDIA GPU?** (nyalakan VM dan beri RTX?), dengan beberapa keterangan. Kalau ada **The start needs … GiB of free memory** (memori bebas kurang), klik **Cancel** dan tutup aplikasi lain dulu. Dua yang lain tidak perlu Anda kerjakan sekarang: peringatan **0 bytes free in huge pages** itu normal, dan perintah daruratnya hanya untuk desktop yang membeku. Petunjuk di foto Anda lebih lengkap.

   Klik **OK** dan tunggu. Pertama kali ini bisa lebih dari setengah menit, dan selama itu desktop bisa diam. Itu belum berarti membeku.
4. Jendela VM terbuka, dengan judul **win11-nvidia on QEMU/KVM**. Itulah layar VM. **Segera klik satu kali di dalamnya**, supaya ketikan Anda masuk ke VM. Kalau Fedora bertanya **Allow inhibiting shortcuts** (boleh memakai semua tombol?), klik **Allow** (izinkan). Begitu baris ini muncul, tekan **Enter** satu kali:

   ```text
   Press any key to boot from CD or DVD......
   ```

   Artinya "tekan sembarang tombol", tetapi di VM ini hanya **Enter** yang berfungsi. Baris itu hilang setelah tiga sampai lima detik. Kalau **Enter** tadi menjawab pertanyaan Fedora, tekan sekali lagi.
5. Kira-kira sepuluh detik kemudian muncul jendela **Windows 11 Setup** dengan latar ungu. Tekan **Ctrl** kiri dan **Alt** kiri bersamaan, supaya mouse bisa keluar dari jendela VM. Tekan tombol **Windows**, lalu klik jendela **QEMU/KVM - blueVM**. Di tab **Setup**, centang **Windows Setup started from the DVD** (pemasang Windows sudah mulai).

**Baris itu terlewat?** Muncul tulisan **BdsDxe: No bootable option or device was found** (VM tidak menemukan sistem untuk dijalankan). Tidak ada yang rusak:

1. Klik satu kali di dalam jendela VM, lalu tekan **Enter**. Muncul menu biru **Please select boot device** (pilih tempat menyala).
2. Pilih **UEFI QEMU DVD-ROM QM00001** dengan tombol panah, lalu tekan **Enter**.
3. Begitu baris tadi muncul lagi, tekan **Enter**.

Kalau tidak berhasil, klik **Force Off...** (matikan paksa) di tab **Setup**, lalu **OK**. Setelah VM mati, klik **Start VM...** di tab itu, lalu **OK**, dan ulangi nomor 4 di atas.

**Jendela VM hitam terus, tanpa tulisan?** Lihat [Windows tidak menampilkan gambar](#windows-tidak-menampilkan-gambar).

### Layar mana yang menampilkan Windows

Keyboard dan mouse selalu lewat jendela VM, juga waktu Anda melihat input DisplayPort. Jadi klik dulu satu kali di dalam jendela VM, baru pilih input DisplayPort dengan tombol di monitor. Kalau tidak, ketikan Anda masuk ke jendela Fedora yang tidak terlihat. Untuk kembali, atau kalau monitor pindah sendiri, pilih lagi input HDMI. Yang mungkin Anda lihat:

| Kapan | Jendela VM di Fedora (input HDMI) | Input DisplayPort |
|---|---|---|
| VM baru menyala | **Press any key…** | Mungkin tulisan yang sama |
| Memasang Windows | Pemasang Windows | Biasanya kosong |
| Setelah driver NVIDIA terpasang | Biasanya Windows dengan taskbar | Layar kedua Windows, biasanya tanpa jendela |
| Setelah **Finalize** | Tidak ada gambar | Windows |

## Langkah C: Pasang Windows

Kerjakan di jendela VM. Kalau mouse tidak bergerak di sana, pakai keyboard: **Tab** untuk pindah, tombol panah untuk memilih di dalam daftar, **Spasi** untuk mencentang, **Enter** untuk menekan tombol.

1. **Select language settings** (bahasa): klik **Next**.
2. **Select keyboard settings** (keyboard): biarkan **US**, klik **Next**.
3. **Select setup option**: biarkan **Install Windows 11** terpilih. Centang **I agree everything will be deleted including files, apps, and settings** (saya setuju semuanya dihapus), lalu klik **Next**. Yang dimaksud hanya disk VM yang masih kosong, bukan SSD di PC Anda.
4. **Product key**: ketik kunci produk Windows Anda. Kalau belum ada, klik **I don't have a product key** (saya tidak punya kunci produk) di kiri bawah. Windows tetap memerlukan lisensi; kuncinya bisa dimasukkan nanti di **Settings > System > Activation**.
5. **Select Image** (pilih edisi): pilih edisi yang sesuai dengan lisensi Anda, misalnya **Windows 11 Home** atau **Windows 11 Pro**. Jangan yang namanya berakhiran **N**, karena edisi itu tanpa pemutar media. Klik **Next**.
6. **Applicable notices and license terms** (syarat lisensi): **Accept** berarti Anda menyetujui syarat dari Microsoft. **Decline** berarti menolak, dan Windows tidak dipasang. Keputusannya milik Anda.

Halaman nomor 7 sampai 11 belum pernah dicoba; namanya diambil dari file ISO Anda.

7. **Select location to install Windows 11** (pilih tempat memasang): daftarnya kosong, karena Windows belum mengenal disk VM. Klik **Load Driver** (muat driver).
8. **Install driver to show hardware** (pasang driver supaya perangkatnya terlihat): klik **Browse** (cari). Buka drive DVD bernama `virtio-win-0.1.302`, lalu folder `viostor`, di dalamnya folder `w11`, dan di dalamnya lagi folder `amd64`. Klik **OK**. Kalau muncul daftar driver, pilih barisnya. Klik **Install** (pasang).
9. Ulangi nomor 7 dan 8 dengan folder `NetKVM`, `w11`, dan `amd64`. Ini driver jaringan.
10. Sekarang harus ada tepat satu disk kosong, sekitar 70 GB. Pilih disk itu, lalu klik **Next**. Kalau tidak ada, atau ada lebih dari satu, jangan lanjut: foto layarnya dan tanya Claude.
11. **Ready to install** (siap memasang): klik **Install**.

Di tab **Setup**, centang **The disk appeared after loading the storage driver** (disknya muncul setelah drivernya dimuat).

Windows lalu menyalin file dan restart beberapa kali. Di PC biasa itu 20 sampai 40 menit; di VM bisa berbeda. Selama itu:

- Jangan mengeklik **Force Off...** dan jangan mematikan PC. Jendela VM bisa hitam beberapa saat.
- Kalau seluruh monitor gelap, mungkin hanya karena PC lama tidak disentuh: gerakkan mouse, lalu masukkan password Fedora Anda.
- Kalau **Press any key to boot from CD or DVD** muncul lagi, jangan tekan apa pun. Terlanjur? Lihat [Pemasang Windows muncul lagi](#pemasang-windows-muncul-lagi).
- Kalau pemasangan berhenti dengan pesan error, foto pesannya dan tanya Claude. Anda bisa [mengulang dari awal](#mengulang-dari-awal-start-over).

## Langkah D: Jawab pertanyaan pertama Windows

Urutan pertanyaannya bisa berbeda.

1. Pilih negara, lalu **Yes**. Pilih keyboard **US**, lalu **Yes**. Untuk keyboard kedua, klik **Skip** (lewati).
2. **Let's connect you to a network** (sambungkan ke jaringan): biasanya Windows sudah tersambung sendiri. Kalau tidak, klik **Install driver** (pasang driver) dan pilih folder yang sama seperti di langkah C nomor 9.
3. Kalau syarat lisensi muncul lagi, klik **Accept** kalau Anda setuju.
4. **Let's name your device** (beri nama): ketik nama, atau klik **Skip**.
5. **How would you like to set up this device?** (PC ini dipakai untuk apa?): pilih **Set up for personal use** (pemakaian pribadi). Masuk dengan akun Microsoft Anda, lalu buat PIN.
6. Pengaturan privasi: pilih sesuka Anda. Kalau Windows menawarkan data dari PC lama, pilih **Set up as new PC** (siapkan sebagai PC baru). Tawaran lain boleh dilewati.

Setelah desktop Windows muncul, centang **Windows finished installing and shows the desktop** (Windows selesai dipasang). Tahap **Install Windows** menjadi **Done**, dan tahap berikutnya menjadi **Now**.

## Langkah E: Pasang driver dan update

Kerjakan di dalam Windows. Setiap kali satu nomor selesai, centang baris yang sama di tab **Setup**.

1. **Installed the virtio-win guest tools from the virtio-win DVD** (alat bantu VM). Buka **File Explorer**, lalu drive DVD `virtio-win-0.1.302`. Klik dua kali `virtio-win-guest-tools.exe` dan ikuti petunjuknya sampai selesai. Restart Windows.
2. **Installed the official NVIDIA driver** (driver NVIDIA resmi).
   - Di browser Windows, buka https://www.nvidia.com/en-us/geforce/drivers/. Pilih **GeForce RTX 3070 Ti** dan **Windows 11**, lalu unduh dan pasang. Layar bisa berkedip atau hitam sebentar.
   - Sejak itu Windows juga tampil di input DisplayPort, sebagai layar kedua. Kalau mouse atau taskbar hilang dari jendela VM, lihat [cara mengembalikannya](#mouse-atau-taskbar-hilang-setelah-driver-nvidia-terpasang).
   - Restart Windows. Klik kanan **Start**, pilih **Device Manager** (daftar perangkat), lalu buka **Display adapters** (kartu grafis). Harus ada **NVIDIA GeForce RTX 3070 Ti** tanpa tanda seru kuning. Satu nama lain di situ wajar: itu layar untuk jendela VM. Kalau RTX-nya tidak ada atau bertanda seru, foto layarnya dan tanya Claude.
   - Driver ini hanya untuk Windows. Jangan pernah memasang driver NVIDIA di Fedora.
3. **Installed the Windows updates and restarted Windows** (update Windows). Buka **Settings > Windows Update**, lalu klik **Check for updates**. Pasang semuanya, restart, dan ulangi sampai tidak ada update lagi. Pertama kali bisa 30 sampai 60 menit.

## Langkah F: Berhenti di tahap Display

Pemasangannya selesai untuk sekarang, dan Windows bisa dipakai di jendela VM. Dua langkah di tahap **Display** (layar) meminta Looking Glass, yang belum dipasang. Jadi tidak ada yang salah kalau tahap itu belum bisa dikerjakan.

Matikan Windows (**Start > Power > Shut down**), lalu kabari Claude bahwa driver NVIDIA sudah terpasang. Claude memandu Anda memeriksa apakah RTX bekerja dengan baik di VM. Tanyakan juga kapan Looking Glass bisa dipasang.

Sampai saat itu:

- Jangan mencentang kedua langkah di tahap **Display**. Kalau dicentang, blueVM mengira layarnya sudah siap dan membuka jalan ke tahap **Finalize**, padahal tahap itu mematikan gambar di jendela VM.
- Abaikan baris **Looking Glass client: SPICE at …** di tab **Setup**.

## Memakai Windows

**Menyalakan.** Buka Virtual Machine Manager, klik baris **QEMU/KVM**, lalu pilih menu **blueVM > Continue Setup...**. Klik **Start VM...**, lalu **OK**. Selalu pakai tombol ini: tombol ▶ di Virtual Machine Manager melewati pemeriksaan blueVM. Kalau **Press any key to boot from CD or DVD** muncul, jangan tekan apa pun; Windows menyala sendiri. Kalau malah pemasang Windows yang tampil, [jangan dilanjutkan](#pemasang-windows-muncul-lagi).

**Membuka jendelanya lagi.** Menutup jendela VM tidak mematikan Windows. Klik **Open Console** (buka layar VM) di tab **Setup** untuk menampilkannya lagi.

**Mematikan.** Di Windows, pilih **Start > Power > Shut down**. Tunggu sampai tab **Setup** menulis **The VM is shut off.** (VM mati). Lakukan ini setiap kali sebelum PC tidur, di-restart, atau dimatikan.

**Windows sendiri macet.** Tunggu beberapa menit. Kalau tetap macet, klik **Force Off...** di tab **Setup**, lalu **OK**. Ini sama dengan mencabut kabel dayanya: pekerjaan yang belum disimpan di Windows hilang.

**Pasang hanya program yang Anda percaya,** sama seperti di PC biasa.

## Tahap yang tersisa di tab Setup

Bagian ini untuk nanti. Setelah Looking Glass terpasang bersama Claude dan menampilkan Windows, centang kedua langkah di tahap **Display**. Versi Looking Glass yang akan dipakai, B7, punya celah keamanan: program jahat di Windows mungkin bisa menjangkau akun Fedora Anda. Jadi tetap pasang hanya program yang Anda percaya.

Sesudah itu masih ada tiga tahap:

- **Security** (keamanan): apakah empat pengaman Windows hidup (**On**), mati (**Off**), atau Anda tidak tahu (**Unknown**)? Tempat melihatnya tertulis di bawah setiap baris. Kalau ada yang mati, tanya Claude.
- **Finalize** (penyelesaian): lihat bagian berikutnya.
- **Testing** (pengujian): coba gambar, suara, internet, dan yang lain di daftarnya. Jawab **Works** (berfungsi), **Does not work** (tidak), atau **Not tested** (belum dicoba).

Kalau semuanya beres, tab itu menulis **Setup finished. Everything you checked was reported working.** (selesai; semua yang Anda periksa berfungsi). Itu menurut jawaban Anda: blueVM tidak memeriksa isi Windows.

### Menyelesaikan pemasangan (Finalize)

Tombol **Finalize...** baru muncul setelah tahap sebelumnya selesai. Tombol ini mengubah dua hal:

- Kedua DVD dilepas dari VM. Sesudah itu file ISO boleh dihapus.
- Layar sementara untuk pemasangan dimatikan. **Jendela VM lalu tidak punya gambar, keyboard, dan mouse.** Jadi tekan tombol ini hanya kalau ketiganya sudah berfungsi di Looking Glass.

1. Buka https://aka.ms/myrecoverykey di HP dan simpan kunci pemulihan BitLocker (enkripsi disk Windows) kalau ada. Windows mungkin memintanya sesudah ini; itu belum diuji. Kalau kuncinya tidak bisa diketik, lihat [bagian berikutnya](#windows-tidak-tampil-setelah-finalize-restore-setup-display).
2. Matikan Windows dari menu **Start**.
3. Klik **Finalize...**. Muncul **Change the devices of 'win11-nvidia'?** (ubah perangkat VM?). Klik **OK**.
4. Klik **Start VM...**, lalu **OK**, dan buka Looking Glass. Jendela VM hanya menulis **Connecting to graphical console for guest**; itu benar.

### Windows tidak tampil setelah Finalize (Restore Setup Display)

Pakai ini kalau Windows tidak tampil di mana pun, atau meminta kunci BitLocker di layar yang tidak menerima ketikan Anda (belum diuji). Jendela VM mendapat gambar, keyboard, dan mouse lagi, jadi kuncinya bisa diketik di sana.

1. Matikan Windows. Kalau tidak bisa, klik **Force Off...**, lalu **OK**.
2. Klik **Restore Setup Display...** (kembalikan layar pemasangan), lalu **OK**.
3. Klik **Start VM...**, lalu **OK**.

Setelah masalahnya beres, matikan Windows dan klik **Finalize...** lagi. Kedua DVD tidak ikut dikembalikan.

## Kalau ada masalah

- [Layar gelap, atau desktop Fedora membeku](#layar-gelap-atau-desktop-fedora-membeku)
- [VM tidak mau menyala](#vm-tidak-mau-menyala)
- [RTX belum siap untuk VM](#menyiapkan-gpu-untuk-vm-prepare-the-gpu-for-the-vm)
- [Baris Press any key to boot from CD or DVD terlewat](#langkah-b-nyalakan-vm)
- [Pemasang Windows muncul lagi, padahal Windows sudah dipasang](#pemasang-windows-muncul-lagi)
- [Pemasangan Windows gagal, dan Anda mau mengulang](#mengulang-dari-awal-start-over)
- [Windows tidak menampilkan gambar](#windows-tidak-menampilkan-gambar), atau [tidak tampil setelah Finalize](#windows-tidak-tampil-setelah-finalize-restore-setup-display)
- Mouse tidak bisa keluar dari jendela VM: tekan **Ctrl** kiri dan **Alt** kiri bersamaan
- [Mouse atau taskbar hilang setelah driver NVIDIA terpasang](#mouse-atau-taskbar-hilang-setelah-driver-nvidia-terpasang)
- [Windows sendiri macet](#memakai-windows)
- [Muncul The VM is paused](#muncul-the-vm-is-paused)

Kalau tidak ada di sini, foto layarnya dan tanya Claude. Kalau di jendela pesannya ada **Details** (rincian), klik dulu supaya isinya ikut terfoto.

### Layar gelap atau desktop Fedora membeku

Kerjakan ini berurutan, sampai desktop kembali:

1. Gerakkan mouse atau tekan **Shift**. Mungkin layarnya hanya mati otomatis karena PC lama tidak disentuh.
2. Pilih input **HDMI** dengan tombol di monitor. Mungkin monitor pindah sendiri ke DisplayPort waktu VM menyala.
3. Tekan **Ctrl** kiri dan **Alt** kiri bersamaan, lalu tunggu satu menit. Mungkin mouse hanya tertahan di jendela VM, atau PC sedang sibuk menyalakan VM.
4. Tekan **Ctrl+Alt+F3**. Muncul layar hitam yang berakhir dengan **login:**. Ketik nama pengguna Anda dan tekan **Enter**. Ketik password Anda, yang tidak terlihat, dan tekan **Enter**.
5. Matikan VM. Ketik perintah ini persis seperti tertulis, lalu tekan **Enter** dan masukkan password sekali lagi:

   ```bash
   sudo virsh -c qemu:///system destroy win11-nvidia
   ```

   Hasil yang benar: **Domain 'win11-nvidia' destroyed**. Kalau tertulis **domain is not running**, VM memang sudah mati. VM dan isinya tidak dihapus, walaupun `destroy` berarti "hancurkan": VM hanya mati seketika, seperti dicabut kabel dayanya. Yang hilang hanya pekerjaan yang belum disimpan di Windows.
6. Tekan **Ctrl+Alt+F2** untuk kembali ke desktop. Kalau tidak muncul, coba **Ctrl+Alt+F1**.
7. Desktop tetap tidak muncul? Tekan **Ctrl+Alt+F3** lagi, lalu restart PC dengan perintah ini. Kalau diminta, masukkan password lagi.

   ```bash
   sudo reboot
   ```

8. Keyboard tidak bereaksi, PC tidak mau restart, atau Anda tidak tahu nama pengguna Anda? Tahan tombol power sampai PC mati, lalu nyalakan lagi. Yang hilang biasanya hanya pekerjaan yang belum disimpan.

VM tidak ikut menyala setelah PC di-restart. Kalau layarnya tetap gelap, pakai petunjuk darurat di [langkah 4 Menyiapkan Fedora](BLUEVM-HOST.md#langkah-4-foto-petunjuk-darurat-ini). Kabari Claude sebelum menyalakan VM lagi.

### VM tidak mau menyala

Tidak ada yang rusak. Cari tulisannya di tabel ini, bereskan, lalu klik tombol Start lagi. Tulisan itu ada di kotak **This keeps the VM from starting:** (ini yang menahan VM) di tab **Setup**, di pertanyaan sebelum VM menyala, atau di jendela pesan, misalnya **The VM cannot start yet.**

| Yang tertulis | Yang perlu dilakukan |
|---|---|
| **The host driver … uses …** | RTX masih dipakai Fedora. Lihat [Menyiapkan GPU untuk VM](#menyiapkan-gpu-untuk-vm-prepare-the-gpu-for-the-vm) |
| **QEMU runs as user qemu and cannot open …** | VM belum boleh membaca file ISO. Klik **Fix Permissions...** di kotak itu, lalu **OK** |
| **The Windows ISO … is gone.** atau **The virtio-win ISO … is gone.** | File ISO-nya dipindah atau dihapus. Kembalikan ke **Downloads** dengan nama yang sama |
| **The virtual network 'default' is not active.** | Jaringan VM mati. Di Virtual Machine Manager, klik baris **QEMU/KVM**, lalu pilih **Edit > Connection Details** (rincian sambungan). Di tab **Virtual Networks** (jaringan VM), pilih **default** dan klik tombol ▶ di bawah daftar (yang ini hanya untuk jaringan) |
| **The start needs … GiB of free memory** | Memori bebas kurang. Tutup aplikasi lain, lalu coba lagi. Kalau tetap kurang, lihat [Memori untuk VM](BLUEVM-HOST.md#memori-untuk-vm) |
| **The VM did not start.** | Klik **Details**. Kalau di sana ada **blueVM hook:**, penjaga VM yang menolak: lihat [VM ditolak](BLUEVM-HOST.md#vm-ditolak). Kalau ada **Permission denied** untuk file ISO, klik **Fix Permissions...** di tab **Setup** |
| **The connection is not active.** | Klik dua kali baris **QEMU/KVM**, lalu masukkan password dalam 30 detik |

### Menyiapkan GPU untuk VM (Prepare the GPU for the VM)

RTX 3070 Ti (di layar disebut **GPU**, kartu grafis) harus diserahkan ke VM lebih dulu: sejak PC dinyalakan, kartu itu dipegang **vfio-pci**, driver yang menyimpannya untuk VM. Sebelum itu VM boleh dibuat, tetapi belum bisa menyala.

**Belum pernah dikerjakan?** Ikuti [langkah 3 sampai 7 di Menyiapkan Fedora](BLUEVM-HOST.md#langkah-3-coba-entri-rescue) berurutan, bersama Claude. Jangan langsung ke perintah `setup-vfio` di langkah 5: langkah 3 dan 4 menyiapkan jalan kembali kalau layar gelap. Selama itu kabel DisplayPort tidak boleh terpasang di RTX: Fedora akan mengira ada dua layar, dan jendela bisa terbuka di layar yang tidak terlihat.

**Sudah dikerjakan, tetapi muncul The host driver nouveau uses …?** Artinya, driver Fedora masih memakai kartu ini.

1. Restart PC dari desktop, dan jangan tekan apa pun sampai desktop muncul. Lalu coba lagi.
2. Masih muncul? Ulangi [langkah 6](BLUEVM-HOST.md#langkah-6-pastikan-rtx-sudah-diserahkan), yang hanya memeriksa. Kalau hasilnya berbeda dari contoh di sana, foto layarnya dan tanya Claude.

### Windows tidak menampilkan gambar

**Saat VM pertama kali menyala, jendela VM tetap hitam.** Gambarnya mungkin tampil di input DisplayPort. Klik satu kali di dalam jendela VM, lalu pindahkan monitor ke sana.

- Ada tulisan **BdsDxe: …**: kerjakan **Baris itu terlewat?** di [langkah B](#langkah-b-nyalakan-vm) sambil melihat layar itu.
- Ada pemasang Windows: kerjakan langkah C di layar itu, dan kabari Claude.
- Kosong juga: kembali ke HDMI, klik **Force Off...** di tab **Setup**, lalu **OK**, dan tanya Claude.

**Windows sudah terpasang, lalu jendela VM hitam.** Mungkin Windows hanya mematikan layarnya karena lama tidak disentuh: klik di dalam jendela VM dan tekan **Shift**. Di tengah pemasangan atau update, tunggu dulu. Kalau setelah satu jam tetap hitam, foto layarnya dan tanya Claude.

**Jendela VM menulis Guest is not running.** VM sedang mati. Nyalakan dari tab **Setup**.

**Jendela VM menulis Connecting to graphical console for guest.** Itu normal setelah **Finalize**. Pakai Looking Glass, atau [kembalikan layarnya](#windows-tidak-tampil-setelah-finalize-restore-setup-display).

### Mouse atau taskbar hilang setelah driver NVIDIA terpasang

Windows sekarang punya dua layar: jendela VM dan input DisplayPort. Mouse atau taskbar bisa berada di DisplayPort, dan jendela VM lalu hanya menampilkan desktop kosong. Cabut kabel DisplayPort dari RTX, supaya layarnya tinggal satu, yaitu jendela VM (belum diuji).

Kabari Claude, karena Looking Glass nanti membutuhkan kabel itu. Sesudah kabelnya dipasang lagi, jendela VM perlu dijadikan layar utama Windows: **Settings > System > Display**, centang **Make this my main display**.

### Pemasang Windows muncul lagi

Itu terjadi kalau Anda menekan tombol saat **Press any key to boot from CD or DVD** tampil, padahal Windows sudah dipasang. Windows Anda tidak hilang, **asal langkah C tidak diulang: langkah itu menghapusnya.** Klik **Force Off...** di tab **Setup**, lalu **OK**; di layar ini tombol itu boleh dipakai. Nyalakan VM lagi, dan kali ini jangan tekan apa pun.

### Muncul The VM is paused

VM dihentikan sementara, biasanya karena SSD Fedora penuh. Kalau Anda sendiri yang mengeklik tombol jeda, langsung ke nomor 2.

1. Kosongkan beberapa GB di Fedora, misalnya hapus unduhan besar dan kosongkan **Trash** (tempat sampah). Jangan menghapus kedua file ISO, dan jangan menghapus file yang namanya diawali `win11-nvidia`: itu disk Windows Anda.
2. Di jendela VM, pilih menu **Virtual Machine > Resume** (lanjutkan). Kalau VM berhenti lagi, foto layarnya dan tanya Claude.

## Mengulang atau menghapus VM

### Mengulang dari awal (Start Over)

Tombol **Start Over...** ada di tab **Setup** selama **Windows finished installing and shows the desktop** belum dicentang. Tombol itu menghapus VM, catatan boot-nya (catatan tempat Windows mulai menyala), dan isi TPM-nya (tempat Windows menyimpan kunci). File ISO tidak dihapus.

1. Kalau VM masih menyala, klik **Force Off...**, lalu **OK**.
2. Klik **Start Over...**. Muncul **Delete the VM 'win11-nvidia'?** (hapus VM ini?).
3. Centang **Also delete the disk volume blueVM created: …** (hapus juga file disknya). Isi disk VM itu hilang.
4. Klik **OK**. Muncul pesan bahwa VM sudah dihapus; tutup saja. Izin folder yang disebut di sana masih diperlukan VM yang baru. Lalu mulai lagi dari [langkah A](#langkah-a-buat-vm).

**Lupa mencentang nomor 3?** File lamanya tetap memakai ruang di SSD. Di Virtual Machine Manager, klik baris **QEMU/KVM**, pilih **Edit > Connection Details**, buka tab **Storage** (penyimpanan), lalu pilih **default**. Pilih file yang namanya diawali `win11-nvidia` dan kolom **Used By**-nya (dipakai oleh) kosong, klik tombol hapus (**Delete volume**) di atas daftar, lalu **Yes**. Kalau ragu, tanya Claude.

### Menghapus VM yang sudah berisi Windows

> Semua file, program, dan pengaturan di Windows itu hilang dan tidak bisa dikembalikan. Salin dulu yang masih Anda perlukan, misalnya ke OneDrive atau Google Drive lewat browser di Windows. Flashdisk belum bisa dipakai di VM ini.

Windows lain dan file di Fedora tidak disentuh.

1. Matikan Windows.
2. Di Virtual Machine Manager, klik baris `win11-nvidia`, lalu pilih menu **Edit > Delete** (hapus).
3. Biarkan **Delete associated storage files** (hapus juga file disknya) tercentang. Di daftar di bawahnya, hanya file `.qcow2` milik VM ini yang boleh tercentang, bukan kedua file ISO.
4. Klik **Delete**, lalu **Yes**. Baris `win11-nvidia` hilang dari daftar.

RTX tetap disimpan untuk VM. Kalau Fedora harus memakainya lagi, ikuti **Mengembalikan RTX ke Fedora** di [Riwayat dan pembatalan](BLUEVM-HOST.md#riwayat-dan-pembatalan).

### Izin folder Home

**Fix Permissions...** membuat VM boleh melewati folder Home Anda. Batalkan hanya kalau VM sudah tidak memakai file ISO, yaitu setelah **Finalize** atau setelah VM dihapus:

```bash
setfacl -x user:qemu ~
```

Perintah ini tidak meminta password dan tidak perlu restart. Kalau berhasil, tidak muncul tulisan apa pun. Untuk memberi izin lagi, klik **Fix Permissions...** saat blueVM menampilkannya.

## Batas versi ini

- blueVM hanya bisa membuat disk Windows sebagai file di SSD Fedora.
- Keyboard dan mouse hanya lewat jendela VM, dan nanti Looking Glass. Itu juga berlaku untuk pilihan **Monitor on the NVIDIA card** di halaman 4. Perangkat USB, misalnya flashdisk atau gamepad, belum bisa diserahkan ke VM.
- Kalau VM terlanjur dinyalakan pertama kali tanpa tombol di tab **Setup**, centang dulu langkah yang sudah selesai. Kalau tidak, Start pertama dari tab itu mengosongkan catatan boot VM.
