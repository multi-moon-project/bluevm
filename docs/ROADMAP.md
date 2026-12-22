# Roadmap blueVM

Dokumen ini adalah urutan implementasi menuju **desktop Windows 11 yang siap dipakai**, bukan berhenti pada VM yang bisa boot. Boot dan fungsi dasar adalah gerbang awal. Alur instalasi, driver GPU resmi, keamanan Windows, display/input/audio/USB/storage, profil Desktop Hardware, serta pengujian aplikasi harus selesai sebagai satu pengalaman produk. Instruksi kerja dan gerbang kualitas untuk agen coding ada di [CLAUDE.md](../CLAUDE.md); kontrak teknisnya ada di [ARSITEKTUR.md](ARSITEKTUR.md).

Fase 0–2 bisa dikerjakan sekarang di mesin Linux apa pun, termasuk VM Linux, dengan memakai test driver libvirt. Fase berikutnya memerlukan hardware yang mendukung passthrough.

Status terkini setiap pekerjaan dicatat di [PROGRESS.md](PROGRESS.md). Checkbox di dokumen ini adalah rencana, bukan status.

**Prioritas hardware.** Uji di hardware asli dikerjakan lebih dulu di [hardware acuan](ARSITEKTUR.md#hardware-acuan): Ryzen 5 5500GT (iGPU untuk host) dan RTX 3070 Ti di ASRock B550 Pro4, dengan Fedora 45 sebagai dual boot di samping Windows ([panduan dual boot](PANDUAN-DUALBOOT.md)). Dukungan Intel hybrid dan AMD dua CCD tetap ada di kode dan diuji dengan data sintetis, tapi uji nyatanya menyusul.

## Ringkasan

| Fase | Isi | Butuh hardware baru? | Ukuran |
|---|---|---|---|
| 0 | Persiapan lingkungan dan fork | Tidak | Kecil |
| 1 | Kerangka kode blueVM | Tidak | Kecil |
| 2 | Deteksi hardware dan Host Check | Tidak (verifikasi akhir: ya) | Sedang |
| 3 | Profil terintegrasi, wizard instalasi, dan Desktop Hardware | Untuk uji nyata | Besar |
| 4 | Helper host `bluevm-host`, hook, validasi, dan rollback | Sebagian | Sedang |
| 5 | Display/input/audio dan integrasi Looking Glass | Ya | Sedang |
| 6 | Pemulihan hardware dan switch GPU dinamis | Ya | Sedang |
| 7 | Validasi aplikasi, performa, dokumentasi, dan rilis beta | Sebagian | Besar |

```
Fase 0 → Fase 1 → Fase 2 ─┬─→ Fase 3 ─→ Fase 5 ─┐
                          └─→ Fase 4 ─→ Fase 6 ─┴─→ Fase 7
                         (kontrak profil dibangun di Fase 3, bukan ditunda)
```

Setelah Fase 2 selesai, Fase 3 dan Fase 4 bisa dikerjakan paralel pada file yang berbeda. Pemilik pekerjaan harus menyelesaikan tes dan integrasi vertikalnya, bukan berhenti setelah membuat rancangan.

## Fase 0: Persiapan

- [ ] Fork virt-manager ke folder ini dengan remote `upstream`, dari branch `main` upstream setelah rilis v5.1.0.
- [ ] Buat repo blueVM sendiri (GitHub atau GitLab) dan push sebagai `origin`.
- [ ] Siapkan Linux untuk pengembangan (disarankan Fedora). Pasang paket `virt-manager` dari distro supaya semua dependensinya ikut terpasang, lalu tambahkan `meson`, `pytest`, `pylint`, dan `pycodestyle`.
- [ ] Jalankan `./virt-manager --connect test://$PWD/tests/testdriver.xml`, lalu `meson setup build && meson test -C build`. Catat tes yang sudah gagal sejak awal sebagai baseline.
- [ ] Pelajari `DESIGN.md`, `CONTRIBUTING.md`, alur wizard VM di `virtManager/createvm.py`, dan alur penambahan PCI host device di `virtManager/addhardware.py`.

**Selesai bila:** aplikasi berjalan dari source dengan test driver, dan hasil tesnya sama dengan baseline upstream.

## Fase 1: Kerangka kode blueVM

- [ ] Buat subpaket `virtinst/bluevm/` dan `virtManager/bluevm/`, masing-masing dengan `meson.build`, lalu daftarkan lewat `subdir('bluevm')` di `virtinst/meson.build` dan `virtManager/meson.build`.
- [ ] Tambahkan menu **blueVM** di jendela utama (`virtManager/manager.py`, `ui/manager.ui`) yang membuka jendela blueVM kosong.
- [ ] Buat file `tests/test_bluevm_*.py` pertama supaya kerangka tes sudah berjalan.

**Selesai bila:** menu blueVM muncul dan membuka jendela kosong, dan hasil tes upstream tetap sama dengan baseline.

## Fase 2: Deteksi hardware dan Host Check

Logika, di `virtinst/bluevm/`:

- [ ] Parsing `<iommuGroup>` dari XML node device PCI. `virtinst/nodedev.py` belum mendukungnya, jadi buat di modul blueVM tanpa mengubah file upstream.
- [ ] Klasifikasi GPU berdasarkan kelas PCI display (`0x03xxxx`) dan vendor: NVIDIA = `0x10de`, sedangkan iGPU = perangkat display non-NVIDIA (Intel `0x8086` atau AMD `0x1002`). Kelas PCI diambil dari elemen `<class>` di XML node device. Kalau elemen itu tidak ada, baca `/sys/bus/pci/devices/<alamat>/class` (khusus koneksi lokal).
- [ ] Penilaian IOMMU group GPU NVIDIA: **siap** bila group hanya berisi fungsi GPU itu sendiri (PCI bridge boleh ada), dan **bermasalah** bila ada perangkat lain. Di platform AMD seperti hardware acuan, group GPU biasanya juga memuat "PCIe Dummy Host Bridge". Host bridge tanpa driver seperti itu tidak menghalangi VFIO, jadi tetap dinilai siap (temuan review HC-4).
- [ ] Pemeriksaan host untuk koneksi lokal: KVM tersedia, IOMMU aktif (kalau tidak ada IOMMU group sama sekali, berarti IOMMU mati), modul `vfio-pci` tersedia, status hugepages, dan iGPU aktif.

Data uji dan tes:

- [ ] `tests/data/testdriver/bluevm-gpu.xml`: iGPU Intel + GPU NVIDIA (VGA dan audio HDMI dalam satu IOMMU group, lengkap dengan elemen `<class>`), plus kasus buruk berupa GPU yang satu group dengan perangkat lain. Data uji upstream belum memuat kelas PCI.
- [ ] Data uji hardware acuan dengan ID asli: RTX 3070 Ti (`10de:2482` dan `10de:228b`) satu group dengan "PCIe Dummy Host Bridge" (`1022:1632`) dan "PCIe GPP Bridge" (`1022:1633`), dan harus dinilai siap. iGPU Cezanne (`1002:1638`, audio HDMI `1002:1637`) berada di group lain, di belakang bridge internal `00:08.1`. Ditambah capabilities CPU 6 core/12 thread.
- [ ] `tests/test_bluevm_detect.py` untuk semua kasus di atas.

UI, di `virtManager/bluevm/`:

- [ ] Halaman **Host Check** dengan status ✅/⚠️/❌ dan saran perbaikan untuk tiap item.

**Selesai bila:** dengan test driver, Host Check menandai GPU NVIDIA sebagai siap pada kasus bagus dan memberi peringatan yang benar pada kasus buruk. Verifikasi akhirnya dilakukan di hardware baru.

## Fase 3: Wizard instalasi dan profil Desktop Hardware

**Spesifikasi teknis:** ikuti [TEKNIK-DESKTOP.md](TEKNIK-DESKTOP.md), terutama urutan T0–T5: artifak baseline dan audit sebelum tuning; profil final hardware-coherent; provisioning yang dapat di-resume; validasi aplikasi per build; dan patch hypervisor hanya setelah gap pada stock stack terbukti.

- [ ] `virtinst/bluevm/plan.py`: menghitung pembagian RAM (default 24 GB untuk VM) dan CPU pinning. Topologi CPU dibaca dari `<host><topology>` di XML capabilities libvirt, yang belum diparsing oleh `virtinst/capabilities.py`. Jenis core Intel hybrid dibaca dari `/sys/devices/cpu_core/cpus` (P-core) dan `/sys/devices/cpu_atom/cpus` (E-core).
- [ ] `virtinst/bluevm/profile.py`: membangun objek `Guest` sesuai [konfigurasi VM target](ARSITEKTUR.md#konfigurasi-vm-target) dengan memakai kelas yang sudah ada di `virtinst` (hostdev, memorybacking, cputune, shmem, tpm).
- [ ] T0: tambahkan `virtinst/bluevm/artifacts.py` dan provider inventory untuk baseline domain, CPUID/hypervisor/timing, SMBIOS/ACPI, PCI/USB, storage/network, serta security state. Hasil guest/host read-only disimpan terstruktur dengan redaction default. Setiap perubahan kemudian dibisect dari satu artifak, bukan sekumpulan tweak acak.
- [ ] Implementasikan [kontrak Profil Desktop Hardware](ARSITEKTUR.md#profil-desktop-hardware-kontrak-implementasi) di `virtinst/bluevm/compatibility.py`. Modelkan opsi terdokumentasi, versioning, audit SMBIOS/ACPI/CPU, multifunction GPU, storage/controller, USB/input, audio/display, serta seluruh perangkat integrasi. Metadata `bluevm` menyimpan preset hardware yang terpisah dari preset RAM; bentuk yang sudah ada dibaca sebagai versi lama dan dimigrasikan secara eksplisit.
- [ ] Rancang perangkat final hardware-coherent: GPU beserta audio sebagai satu fungsi group yang wajar, audit storage/USB/NIC/audio virtual dan opsi dedicated passthrough berbasis gap terukur. Cegah disk OS host atau device kritis ikut diteruskan. Secure Boot/TPM/VBS/HVCI dan pemasangan driver harus lulus pada setiap opsi final yang ditawarkan; virtual disk dan Looking Glass dinyatakan jelas, bukan disamakan dengan physical device.
- [ ] Opsi CPU `hidden KVM`, Hyper-V vendor ID, SMBIOS/ACPI, dan timing harus memiliki alasan fungsional, disclosure, before/after evidence, dan tes security/driver. Tidak ada opsi yang menyatakan VM undetectable atau patching driver/aplikasi pihak ketiga. Gap pada stock KVM/QEMU/OVMF dikerjakan sebagai evaluasi patch minimal terpisah dengan rollback dan reproducible build, bukan requirement default.
- [ ] Refactor builder ke modul perangkat yang sesuai tanggung jawabnya agar boot dasar dan profil desktop tidak bercabang menjadi duplikat. Snapshot XML tahap instalasi dan tahap final memperlihatkan perangkat sementara yang harus dilepas, perubahan yang disengaja, dan tidak ada perangkat default yang kembali lewat `Guest.set_defaults()`.
- [ ] Wizard di `virtManager/bluevm/` memandu pemeriksaan host, pilihan preset desktop/balanced, ISO Windows dan virtio-win, disk, GPU, USB/input, audio, serta display. Ringkasan memperlihatkan resource dan diff perangkat yang dapat dimengerti pengguna, termasuk peringatan dan tindakan berisiko yang membutuhkan konfirmasi.
- [ ] Wizard tidak selesai di tombol Create. Tambahkan state machine `provisioning.py` dan langkah UI untuk instalasi Windows, driver resmi NVIDIA/virtio, looking-glass guest, validasi keamanan, finalisasi perangkat, dan uji fungsi. Simpan checkpoint aman agar reboot dapat dilanjutkan; jangan mengandalkan deteksi teks layar untuk otomatisasi Windows.
- [ ] Lampirkan ISO driver virtio-win saat instalasi, lalu lepas ISO dan perangkat display sementara setelah tak lagi dibutuhkan. Sediakan audio yang berfungsi pada sambungan langsung maupun Looking Glass. Passthrough USB/controller perangkat input ditawarkan hanya setelah IOMMU, penggunaan perangkat oleh host, dan dampaknya diperiksa.
- [ ] Tandai VM buatan blueVM lewat `<metadata>` berversi supaya hook dapat mengenalinya dan migrasi profil dapat diaudit. Validasi nesting VBS/HVCI, Secure Boot, dan TPM sebelum uji hardware; test driver hanya membuktikan generasi/validasi konfigurasi, bukan fungsi Windows.
- [ ] Tes membandingkan XML awal/final dengan `tests/data/bluevm/compare/`, menguji fixture hardware acuan dengan ID asli, migrasi profil, perangkat yang tidak didukung, dan gagal-resume setiap tahap. Laporkan kebutuhan API/libvirt yang tidak tersedia sebagai gap eksplisit.

**Selesai bila:** wizard menuntun pengguna sampai Windows berfungsi dengan driver GPU resmi, perangkat final lengkap, dan checkpoint yang dapat dipulihkan. Konfigurasi final dapat direproduksi dan direview. Verifikasi boot saja belum memenuhi gerbang Fase 3.

## Fase 4: Helper host `bluevm-host` dan hook libvirt

- [ ] Program `bluevm-host`, didaftarkan di `meson.build` dengan pola yang sama seperti `virt-install`, beserta skrip `./bluevm-host` di root repo untuk dijalankan dari source. Perintahnya:
  - `check`: diagnosa lengkap, versi teks dari Host Check.
  - `setup-iommu`: menambah parameter kernel yang dibutuhkan lewat tool bootloader distro, misalnya `grubby` di Fedora. Di Intel biasanya perlu `intel_iommu=on`; di AMD IOMMU sudah aktif otomatis kalau diaktifkan di BIOS. `amd_iommu=on` bukan nilai yang valid dan diabaikan kernel, jadi jangan ditambahkan. `iommu=pt` bersifat opsional.
  - `hugepages alloc|free`: alokasi dan pelepasan hugepages.
  - `install-hooks`: memasang hook libvirt.
- [ ] Aturan polkit di `data/bluevm/` supaya GUI bisa memanggil `bluevm-host` lewat pkexec dengan konfirmasi password.
- [ ] Hook `/etc/libvirt/hooks/qemu.d/bluevm`: alokasi hugepages di `prepare begin` dan pelepasan di `release end`, hanya untuk VM yang punya metadata blueVM. XML domain diterima hook lewat stdin. **Hook tidak boleh memanggil API libvirt**, karena bisa menyebabkan deadlock.

**Selesai bila:** mulai dari instalasi distro yang bersih, `bluevm-host check` lalu perintah setup membuat host siap passthrough tanpa perlu mengedit file secara manual. Setiap aksi menyimpan perubahan sebelumnya, menyediakan rollback, menguji kegagalan di tengah proses, dan tidak memerlukan penonaktifan proteksi host yang tidak berkaitan.

## Fase 5: Integrasi Looking Glass

Rancangan rincinya ada di [rancangan/FASE5-LOOKING-GLASS.md](rancangan/FASE5-LOOKING-GLASS.md). Penyimpangannya dari daftar ini, misalnya KVMFR yang ditunda, dijelaskan di bagian 14 rancangan itu.

- [ ] Deteksi Looking Glass client dan versinya. Per Desember 2026, B7 adalah rilis stabil terbaru, sedangkan B8 masih release candidate.
- [ ] Tombol **Buka layar VM**, plus opsi membuka otomatis saat VM start (bisa dimatikan).
- [ ] Ukuran shared memory dihitung otomatis dari resolusi, dengan rumus di ARSITEKTUR.md.
- [ ] Beralih ke modul kernel KVMFR (`/dev/kvmfr0`) untuk performa yang lebih baik. `bluevm-host` mengatur pemuatan modul dan izin aksesnya.
- [ ] Panduan pemasangan Looking Glass host di guest Windows.

**Selesai bila:** layar VM tampil di monitor utama (iGPU) lewat Looking Glass, dengan keyboard, mouse, audio, clipboard, USB/input pilihan, refresh rate yang dituju, dan pemulihan sesudah disconnect berfungsi. Ukur frame time dan latensi input/display, bukan hanya keberhasilan jendela dibuka.

## Fase 6: Switch GPU dinamis host ↔ VM

- [ ] Saat VM mati, GPU NVIDIA kembali ke driver `nvidia` di host supaya bisa dipakai untuk CUDA/AI. Saat VM start, GPU otomatis pindah ke `vfio-pci`.
- [ ] Sebelum VM start, periksa proses yang membuka `/dev/nvidia*` dan tawarkan untuk menutupnya.
- [ ] Pastikan compositor desktop tidak membuka GPU NVIDIA, misalnya dengan udev tag `mutter-device-ignore` untuk GNOME atau variabel `KWIN_DRM_DEVICES` untuk KDE.

**Selesai bila:** VM bisa start dan stop 20 kali berturut-turut tanpa reboot host, dan GPU bisa dipakai CUDA di host saat VM mati.

Di hardware acuan, fase ini menyusul setelah passthrough biasa stabil. Selama itu host tidak memasang driver NVIDIA, jadi RTX 3070 Ti dipegang driver bawaan `nouveau` (lihat [panduan dual boot, Tahap 9](PANDUAN-DUALBOOT.md#jangan-pasang-driver-nvidia-di-fedora)). Sejak W0 profil blueVM memakai `managed='no'`: libvirt tidak lagi menukar `nouveau` dengan `vfio-pci` saat VM start dan stop, dan menolak menyalakan VM selama ada fungsi GPU yang belum terikat ke `vfio-pci`. Karena itu, sejak uji passthrough pertama di Fase 3, kartu diikat ke `vfio-pci` sejak boot (`bluevm-host setup-vfio`, D-01). Mencegah GNOME memakai kartu itu saja tidak cukup untuk menyalakan VM blueVM. Bila fase ini nanti mengembalikan kartu ke driver host di antara sesi VM, blueVM sendiri yang memindahkan driver secara eksplisit, bukan libvirt. Untuk itu GNOME harus dicegah memakai kartu itu (misalnya dengan tag udev `mutter-device-ignore` untuk node DRM kartu NVIDIA), dan proses yang membuka `/dev/dri/card*` dan `/dev/dri/renderD*` milik kartu itu harus diperiksa, bukan hanya `/dev/nvidia*`. VM yang dibuat sebelum W0 masih `managed='yes'` dan tidak diubah otomatis. Karena Secure Boot aktif, driver NVIDIA di host nantinya juga butuh penandatanganan modul (MOK).

## Fase 7: Validasi produk dan rilis beta

- [ ] Profil siap pakai: **Desktop Hardware** (preset performa dan hardware terintegrasi), **Seimbang** (16 GB/16 GB), dan **AI/CUDA**. Perubahan profil diverifikasi terhadap driver resmi dan migrasi konfigurasi memiliki jalur rollback.
- [ ] Validasi Windows 11 dengan Secure Boot, TPM 2.0, VBS/HVCI, dan Windows Update pada hardware acuan. Jalankan matriks fungsi display, input, audio, USB/controller, jaringan, disk, clipboard, sleep/shutdown/restart, serta restart host pada kondisi yang diizinkan.
- [ ] Bentuk `docs/COMPATIBILITY.md` dan laporan reproduksibel untuk aplikasi grafis, rendering, dan pemeriksaan lingkungan perangkat keras yang ketat. Target eksplisitnya **Valorant + Vanguard**: boot→launch→login pada akun/izin pengguna→training→match pilihan pengguna→reboot→ulangi, pada hardware acuan dan build spesifik. Simpan error/code/result dan seluruh versi. Keberhasilan diberi status `tested-supported` hanya pada build tersebut; kegagalan yang bersumber kebijakan tetap dicatat `application-policy blocked`. Tidak ada klaim undetectable permanen atau keamanan akun.
- [ ] Ukur CPU/GPU/disk, frame time, frame pacing, serta latensi input/display terhadap baseline Windows native. Jangan menonaktifkan mitigasi keamanan, VBS/HVCI, atau isolasi IOMMU demi performa tanpa persetujuan eksplisit.
- [ ] Jalankan start/stop/restart minimal 20 siklus, simulasi kegagalan provisioning, rollback helper, dan upgrade profil. Pastikan perangkat sementara sudah dibersihkan pada konfigurasi final, tidak ada perubahan tak diinginkan pada host atau VM lain, dan recovery tersedia.
- [ ] Rebranding penuh, paket RPM untuk Fedora lebih dulu, lalu DEB atau Flatpak bila integrasinya sesuai, serta dokumentasi pengguna dalam bahasa Indonesia dan Inggris.

**Selesai bila:** seluruh gerbang definisi selesai di `CLAUDE.md` dipenuhi, wizard siap digunakan pengguna tanpa edit manual, dan laporan menyatakan dengan tepat apa yang telah diverifikasi serta apa yang masih bergantung pada pihak ketiga.
