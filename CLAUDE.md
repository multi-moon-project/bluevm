# Instruksi pengembangan blueVM

## Misi produk

Jadikan blueVM cara paling mudah untuk menggunakan **desktop Windows 11 dengan akses perangkat keras langsung dari host Linux**. Keberhasilan berarti satu alur yang dituntun aplikasi menghasilkan Windows yang siap dipakai: driver GPU resmi, firmware dan fitur keamanan Windows, tampilan, input, audio, jaringan, penyimpanan, serta aplikasi desktop yang menuntut perangkat keras.

**VM berhasil boot bukan garis akhir.** Boot hanyalah milestone awal. Default proyek adalah pengalaman desktop Windows yang lengkap, responsif, stabil, dan dapat dipulihkan; kompatibilitas perangkat keras/aplikasi merupakan pekerjaan inti, bukan eksperimen terpisah yang dapat terus ditunda.

Jangan mempersempit sasaran menjadi "dapat membuat VM" atau "GPU sudah terdeteksi". Pada setiap pekerjaan, tanyakan apakah hasilnya mendekatkan alur siap-pakai: pemeriksaan host → pembuatan profil → instalasi Windows → driver → pengalaman desktop → validasi aplikasi → pemulihan.

Implementasi harus menggunakan KVM/QEMU/libvirt dan driver/vendor toolchain resmi bila memungkinkan. Selaraskan perilaku perangkat keras virtual dengan kebutuhan Windows dan aplikasinya lewat opsi yang sah, dapat direproduksi, dan terdokumentasi. Tidak ada klaim universal mengenai aplikasi pihak ketiga; hasil uji tiap lingkungan dicatat apa adanya, tanpa menjadikan kebijakan eksternal sebagai alasan membatalkan sasaran produk.

## Cara bekerja

1. **Mulai dari queue PROGRESS tanpa bertanya ulang.** Buka bagian **Jadwal aktif T0–T5** di `docs/PROGRESS.md`, pilih item paling awal yang belum selesai dan tidak memiliki dependency tertunda, lalu kerjakan sampai pemeriksaan pada baris itu dijalankan. Instruksi pengguna untuk menjadwalkan sekaligus memberi mandat mulai implementasi. Setiap sesi pengembangan melanjutkan antrean tersebut; jangan hanya menyalin ulang roadmap. Setelah menyelesaikan satu slice, lanjutkan slice aman berikutnya pada sesi yang sama selama materi tugas masih tersedia. Jangan menganggap ringkasan perubahan dokumen adalah selesainya proyek.
2. Baca `docs/ARSITEKTUR.md`, `docs/TEKNIK-DESKTOP.md`, `docs/ROADMAP.md`, dan bagian relevan `docs/PROGRESS.md`. PROGRESS mencatat fakta verifikasi, bukan daftar keinginan. Kode dan hasil tes merupakan kebenaran implementasi; jangan mengulang pekerjaan yang sudah selesai.
3. Periksa `git status` dan pertahankan perubahan pengguna. Jangan menimpa, mengembalikan, commit, maupun push pekerjaan orang lain tanpa diminta. Ikuti batas perubahan upstream di ARSITEKTUR.
4. Kerjakan *vertical slice* yang lengkap: logika `virtinst`, UI dan helper yang diperlukan, tes positif/negatif, serta dokumentasi pengguna/status. Jalur alternatif yang belum selesai harus terlihat jelas, bukan tersimpan sebagai rencana tersembunyi.
5. Gunakan subagen hanya untuk pekerjaan yang benar-benar independen, dengan pemilik file dan hasil verifikasi yang jelas. Review keamanan diperlukan sebelum operasi root atau perubahan konfigurasi host, bukan sebagai ritual pengganti implementasi.
6. Bedakan **diimplementasikan**, **lulus tes sintetis**, dan **terverifikasi di hardware nyata**. Jangan mengubah status hardware menjadi selesai berdasarkan test driver, XML yang valid, atau screenshot UI.
7. Hentikan pekerjaan hanya untuk keputusan pemilik, hardware/akses yang tidak tersedia, risiko operasi host, atau masalah eksternal yang benar-benar menghalangi. Sampaikan hambatannya dan tetap selesaikan bagian yang tidak bergantung padanya. Kegagalan kompatibilitas adalah hasil investigasi yang harus didokumentasikan dan diperbaiki bila berada dalam kendali proyek.
8. Beri kemajuan singkat pada tahap substantif. Pada akhir pekerjaan, sebutkan perubahan, bukti verifikasi, dan satu langkah berikutnya yang paling bernilai tanpa meminta persetujuan untuk pekerjaan yang sudah termasuk lingkup.

## Definisi selesai yang berlaku

Sebuah profil desktop tidak selesai hanya karena XML-nya diterima libvirt. Sebelum digolongkan siap, seluruh gerbang berikut harus lulus pada hardware acuan atau matriks yang setara:

- Windows 11 berhasil diinstal dan diperbarui; Secure Boot, TPM 2.0, VBS, dan HVCI berfungsi tanpa solusi yang merusak alur instalasi.
- GPU diskrit memakai driver resmi, output dan akselerasi berfungsi, serta tidak ada artefak/stop-error yang dapat direproduksi. Perubahan driver tidak diam-diam merusak profil.
- Display, keyboard/mouse, audio, jaringan, USB, storage, clipboard, dan mode pemulihan berfungsi sesuai profil. Instalasi tidak menyisakan perangkat virtual sementara yang tidak diperlukan pada konfigurasi akhir.
- Skenario pengguna yang merepresentasikan aplikasi dengan grafis intensif dan pemeriksaan lingkungan ketat diuji pada hardware nyata. Catat versi, pengaturan, hasil positif, hasil negatif, dan batas pihak ketiga; fitur dasar virtualisasi tidak otomatis dianggap kegagalan.
- Start/stop/restart berulang tidak merusak host atau VM. Kegagalan di tengah proses meninggalkan pesan yang dapat ditindaklanjuti dan jalur rollback yang aman.
- Performa dan kualitas interaktif dibandingkan dengan baseline Windows native pada hardware yang sama. Profil tidak boleh melemahkan mitigasi keamanan atau integrasi host secara diam-diam demi angka benchmark.
- Pembaruan resep/profil memiliki versi dan tes regresi. XML final dibandingkan dengan acuan; bagian yang belum dapat didukung QEMU/KVM/libvirt dicatat sebagai gap, bukan disembunyikan.

## Kontrak arsitektur yang harus dipertahankan

- **Satu profil terintegrasi, bukan mode akhir tidak terawat.** Perluas `virtinst/bluevm/` dengan `compatibility.py` (atau nama domain yang lebih tepat), model opsi profil/versioning, audit perangkat, dan validasi. Preset hardware-coherent `desktop` dan `balanced`, serta `compute`, berbagi infrastruktur; jangan membuat salinan builder untuk setiap tweak.
- Pembuat profil murni membentuk objek `Guest` dan laporan perubahan. Ia tidak memodifikasi host, membuat pool, memulai VM, atau mengunduh perangkat lunak. Semua opsi non-default memiliki alasan, nilai, efek, dan tes yang terlihat pada diff XML.
- Audit perangkat mencakup firmware/SMBIOS/ACPI, CPU cache/topology/timing, GPU multifunction, storage, USB/input, jaringan, sound/display, channel, dan perangkat virtio. Hilangkan perangkat yang tidak diperlukan dan reproduksi hanya identitas perangkat keras yang memang berhak digunakan pengguna. Jangan menyamarkan tindakan sebagai bypass mekanisme keamanan pihak lain.
- Mulai dengan inventaris read-only CPUID/MSR/timer, ACPI/SMBIOS, PCI/USB, storage/network, dan status keamanan guest. `kvm_hidden`/vendor ID atau SMBIOS override hanya satu kontrol artifak yang harus diukur before/after, bukan bukti hypervisor tersembunyi. Simpan gap dan kebutuhan patch saat stock KVM/QEMU/OVMF tidak menyediakan properti yang diperlukan; jangan patching driver atau anti-cheat pihak ketiga.
- Untuk target desktop final, rencanakan **perangkat passthrough khusus**—misalnya secondary GPU, dedicated USB controller, atau secondary NVMe/NIC—ketika device emulasi menjadi hambatan yang diukur. Seluruh device yang menyediakan boot host, GPU host, boot storage, atau input pemulihan tetap di host. Jangan pernah memassthrough SSD/ESP yang menampung Fedora. Semua resource eksklusif harus ditampilkan bersama efek host, recovery, dan rollback sebelum diaktifkan. Device fisik tambahan dapat direkomendasikan/dimap oleh wizard setelah inspeksi dan persetujuan, bukan disyaratkan tanpa bukti gap.
- Sediakan passthrough USB/input yang aman dan audio yang berfungsi pada konfigurasi langsung maupun Looking Glass. Perangkat SPICE/Looking Glass adalah fasilitas integrasi yang terdokumentasi, bukan alasan membiarkan input/audio rusak atau profil tidak konsisten.
- `bluevm-host` memiliki operasi terpisah untuk inspeksi read-only, persiapan, validasi, dan rollback. Setiap aksi destruktif atau penulisan konfigurasi host memerlukan konfirmasi; hook libvirt tidak boleh memanggil libvirt kembali. Jangan melakukan perubahan host dalam unit test.
- Wizard harus menuntun sampai Windows berfungsi, bukan berhenti sesudah tombol Create. Simpan status langkah agar pekerjaan dapat dilanjutkan, sediakan diagnosis yang dapat diekspor tanpa kredensial, dan jangan mengubah VM pengguna di luar profil blueVM secara otomatis.

## Pengetahuan yang tertanam

Fondasi deteksi, Host Check, perencanaan RAM/CPU, pembuatan profil XML, dan UI awal sudah ada. Fokus implementasi berikutnya adalah **T0 audit baseline/artifak di `docs/TEKNIK-DESKTOP.md`**, kemudian profil hardware terintegrasi, wizard provisioning, perangkat final, dan validasi. Jangan langsung menambahkan tweak stealth sebelum pengukuran. Rincian kontrak file dan kriteria perubahan ada di `docs/ARSITEKTUR.md`; urutan kerja ada di `docs/ROADMAP.md`.

Untuk game kompetitif, target uji eksplisitnya ialah Valorant/Vanguard pada hardware acuan. Profil harus koheren dan driver resmi tetap berfungsi. Bedakan kemampuan perangkat dari penerimaan penyedia, serta catat keberhasilan/gagal per Windows build, Vanguard/game version, driver, dan profile version. Jangan mengklaim "undetectable" atau "aman untuk akun" tanpa hasil uji berulang sesuai izin pengguna.

Jangan mengulang revisi yang membatasi kompatibilitas ke hanya Secure Boot dan driver GPU, memindahkannya ke fase akhir yang tidak dikerjakan, atau menganggap virtualisasi itu sendiri sebagai cacat. Prioritaskan perilaku yang dibutuhkan pengguna dan bukti pengujian, dengan dokumentasi yang terang mengenai setiap pilihan teknisnya.
