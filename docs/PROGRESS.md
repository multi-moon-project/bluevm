# Progress blueVM

Checkpoint terakhir: **23 Desember 2026**. Dokumen ini adalah **queue kerja yang wajib dijalankan**, bukan hanya riwayat. Gunakan [Jadwal aktif T0–T5](#jadwal-aktif-t0t5) sebagai urutan kerja harian; proyek tidak berhenti setelah penulisan rancangan. Rencana lengkapnya ada di [ROADMAP.md](ROADMAP.md), spesifikasi teknisnya di [TEKNIK-DESKTOP.md](TEKNIK-DESKTOP.md), dan alasannya di [ARSITEKTUR.md](ARSITEKTUR.md).

**Eksekusi dimulai 20 Desember 2026:** T0 ditandai `[~]` dan langsung dikerjakan: audit domain read-only, normalisasi artifak, serta redaction dan laporan terukur memakai test driver. Lihat hasil verifikasi per item; jangan mengganti statusnya dari rencana ke selesai tanpa bukti. *Koreksi status (21 Desember 2026): T0 tidak dikerjakan di jalur ini dan T0-A berstatus `[-]` (lihat catatan di [Jadwal aktif T0–T5](#jadwal-aktif-t0t5)). File `virtinst/bluevm/artifacts.py` yang sudah ada belum punya tes dan tidak dirawat di sini.*

**Pengembangan berlanjut di Fedora sejak 22 Desember 2026.** Folder ini hasil clone dari GitHub (Cara 1), commit `49d87bb62`. Titik beku Windows 21 Desember 2026 sudah berakhir. Pemilik belum menyebut perubahan di Windows setelah commit itu, jadi GitHub dianggap salinan terbaru. Urutan kerja ada di [PINDAH-KE-FEDORA bagian 5](PINDAH-KE-FEDORA.md#5-urutan-pekerjaan-di-fedora).

Legenda: `[x]` selesai dan sudah diverifikasi · `[~]` sedang dikerjakan atau baru sebagian · `[ ]` belum dikerjakan

## Ringkasan

| Fase | Status | Keterangan |
|---|---|---|
| 0. Persiapan | Selesai | Repo `origin` berisi commit pertama blueVM; lingkungan uji Fedora siap dan baseline-nya tercatat |
| 1. Kerangka kode | Selesai | Paket, menu, jendela, dan tes sudah jalan. Hasil seluruh tes upstream sama dengan baseline |
| 2. Deteksi + Host Check | Selesai | Terverifikasi di hardware nyata, 22 Desember 2026: 11 dari 11 OK, lewat `bluevm-host check` dan di halaman Host Check aplikasi |
| 3. Wizard dan profil terpadu | Sebagian | Perencana RAM/CPU, XML profil (GPU `managed='no'`), inti provisioning (W1), model pembuatan VM (W2), infrastruktur tes GTK (W3), jendela wizard (W4), perlindungan disk (W1b), dan tab Setup (W5) lulus tes sintetis; panduan wizard (W6) menyusul; Desktop Hardware belum |
| 4. `bluevm-host` + hook | Sebagian | Rancangan final; S1, S2, S3, dan S6 selesai dan lulus tes sintetis. Perintah read-only `bluevm-host check` terverifikasi di hardware nyata, 23 Desember 2026: 17 OK dan 2 informasi sebagai pengguna biasa, 18 OK dan 1 informasi sebagai root, tidak ada masalah. Slice lainnya dikerjakan di Fedora |
| 5. Looking Glass | Belum | Rumus ukuran shared memory sudah dipakai pembuat XML profil |
| 6. Switch GPU dinamis | Belum | |
| 6.1 | Tergabung ke Fase 3 | [Rancangan profil Desktop Hardware](ROADMAP.md#fase-3-wizard-instalasi-dan-profil-desktop-hardware); implementasi belum |
| 7. Profil, rebranding, rilis | Belum | Profil memori "Seimbang" (16 GB) sudah ada di perencana |

## Jadwal aktif T0–T5

> **Status jujur (20 Desember 2026): track T0–T5 ini tidak sedang dikerjakan.** Inti teknisnya di [TEKNIK-DESKTOP.md](TEKNIK-DESKTOP.md) adalah mengaudit lalu "menormalkan" artifak yang menandai VM (CPUID/hypervisor/firmware/timing, opsi `kvm_hidden`/`vendor_id`/SMBIOS, sampai patch QEMU/KVM/OVMF) dan mengukurnya sampai **Valorant/Vanguard** tidak lagi menolak VM. Itu sama dengan upaya melewati deteksi VM milik anti-cheat, yaitu bagian yang sejak awal proyek ini disepakati **tidak dibuat**. Pagar metode di dokumen itu (tidak mematikan VBS/HVCI, tidak menyentuh biner Vanguard, pelaporan jujur) membatasi caranya, bukan tujuannya. Pekerjaan yang dilanjutkan adalah jalur sah: VM passthrough yang benar, panduan dual boot, dan uji kompatibilitas yang jujur — termasuk mencatat bahwa anti-cheat kernel seperti Vanguard bisa tetap menolak VM dan blueVM tidak berusaha mengalahkannya.

Urutan ini mulai dijalankan **20 Desember 2026** dan dilanjutkan setiap sesi pengembangan. Tanggal mulai/verifikasi dicatat saat item bergerak, tanpa tenggat kalender palsu untuk pekerjaan riset/hardware. Item hanya berstatus selesai jika bukti pada kolom gerbang berhasil **dan** tes `tests/test_bluevm_*.py` tidak bertambah gagal.

| Urutan | Status | Pekerjaan dan pemilik file | Mulai/verifikasi | Gerbang untuk melanjutkan |
|---|---|---|---|---|
| **T0-A** | `[-]` | `virtinst/bluevm/artifacts.py`: audit domain read-only; normalisasi artifak CPU/hypervisor/firmware/perangkat; redaction; laporan JSON/human-readable; `tests/test_bluevm_artifacts.py`. **Tidak dikerjakan** (lihat catatan status di atas) karena "normalisasi artifak … agar diterima Vanguard" adalah inti anti-deteksi. File `artifacts.py` sudah ada di repo sejak 20 Desember 2026, ditambahkan di luar jalur ini dan tidak dirawat di sini (lihat [Butuh keputusan pemilik](#butuh-keputusan-pemilik)) | — | — |
| **T0-B** | `[ ]` | Provider guest baseline/inventory dengan kontrol jelas; inventory yang tidak dieksekusi diberi `not-tested`. Fingerprint hardware dan redaction identitas pengguna | Setelah T0-A | Snapshot fixture host/native/guest tanpa kredensial; tidak ada pemindaian aplikasi/host diam-diam |
| **T1-A** | `[ ]` | `compatibility.py`: HardwareRecipe v2, fingerprint mismatch, opsi perubahan yang beralasan; audit install/final XML | Setelah T0-A | Golden install/final dan migration v1→v2; set_defaults tidak mengembalikan device sementara |
| **T1-B** | `[ ]` | Profiler CPU/firmware/PCIe/USB/storage/network; opsi `hidden KVM`/vendor/SMBIOS/timing berbasis before/after measurement | Setelah T0-B pada hardware | Tes driver OEM+SB/TPM/VBS/HVCI dan laporan gap. Tidak ada tuning acak |
| **T2-A** | `[ ]` | `provisioning.py`: state machine install→drivers→security→finalize→validate, checkpoint/resume, failure injection | Setelah T1-A | Resume/restore test setiap stage; Create tidak menandai VM ready |
| **T2-B** | `[ ]` | `bluevm-host` plan/apply/rollback, polkit, transaksi GPU/USB/storage/hugepages | Setelah T2-A dengan fake executor; root/hardware terpisah | Test partial cleanup, rebind failure, storage/ESP/host-device guards, host recovery |
| **T3-A** | `[ ]` | Wizard ISO→pilih perangkat→wizard driver→finalisasi; output direct dan opsi Looking Glass/USB/NIC/audio berdasarkan gap | Setelah T1-A/T2-A | Windows terinstal+diperbarui+driver OEM+input/display/audio/disk/network lulus hardware |
| **T3-B** | `[ ]` | Dedicated device hanya jika diperlukan: secondary GPU/NVMe/USB/NIC; audit model disk virtual dan pilihan integrasi | Setelah T3-A | IOMMU topology+data-loss/recovery review. SSD/ESP Fedora dan device kritis host tidak dipassthrough |
| **T4-A** | `[ ]` | Baseline native-vs-VM, cold boot 3x, update Windows/NVIDIA, CPU/GPU/frame-time/input/display benchmark | Setelah T3-A/hardware | Metode dan raw results disimpan; tidak ada mitigasi/VBS dimatikan demi skor |
| **T4-B** | `[ ]` | **Valorant/Vanguard test dengan akun/izin pengguna**: boot→launch→login→training→match→exit→reboot→repeat; `docs/COMPATIBILITY.md` | Setelah T4-A dan persetujuan pengguna | Status per build `tested-supported`/`tested-blocked`/`regressed`; kesuksesan boot saja tidak cukup |
| **T5** | `[ ]` | Gap report dan desain minimal upstream patch KVM/QEMU/OVMF jika ada permukaan yang tak dapat diubah via opsi stock | Hanya jika T1-B/T4-B membuktikan gap | Patch source/reproducer/tests/security/upgrade/review terpisah. Tidak menjadi backend default tanpa persetujuan |

### Aturan eksekusi queue

- Pada setiap permintaan pengembangan, mulai dari baris aktif pertama, bukan merancang ulang proyek dari awal. Jalankan T0-A→T0-B bersamaan dengan bagian T1-A y

ang independen hanya jika file owner berbeda dan kontrak datanya stabil.
- Jika hardware/akun belum tersedia, jangan menghentikan semua pekerjaan: tetap implementasikan model, fixture, tes sintetis, dry-run/fake executor, rollback, dan report yang dapat dibuktikan. Tandai fungsi runtime sebagai belum diverifikasi.
- Jika pekerjaan selesai sebagian pada akhir sesi, catat jalur file, perintah tes, hasil tes, keputusan, dan next slice pada barisnya. Jangan memakai `[x]` berdasarkan XML valid, desain lengkap, atau rencana pengujian.
- Item `[ ]` hardware memiliki prerecord `"waiting for approved hardware test"` hanya setelah implementasi dan tes sintetisnya selesai; itu bukan status siap-pakai.
- Setiap penyimpangan API dan keputusan hardware ditulis bersama link rancangan di ARSITEKTUR/TEKNIK-DESKTOP. Tidak ada commit/push atau perubahan host tanpa izin eksplisit.

## Hardware acuan

Pekerjaan awal difokuskan ke satu mesin: PC pemilik setelah CPU dan GPU-nya diganti pada 21 Desember 2026. Data di tabel ini diperiksa langsung di PC tersebut secara read-only pada 20 Desember 2026, atas izin pemilik. Kolom kanan adalah rencana saat itu; keadaan sebenarnya sejak 22 Desember 2026 ada di [daftar pekerjaan Fedora](#rencana-kerja-sampai-pindah-ke-fedora).

| Komponen | Sekarang | Mulai 21 Desember 2026 (target blueVM) |
|---|---|---|
| Motherboard | ASRock B550 Pro4, BIOS P4.00 | Sama |
| CPU | Ryzen 7 5700X (8 core/16 thread, tanpa iGPU) | **Ryzen 5 5500GT** (6 core/12 thread, iGPU Radeon untuk host) |
| GPU | Radeon RX 7800 XT | **GeForce RTX 3070 Ti**, diserahkan ke VM |
| RAM | 2×16 GB DDR4-3200, tapi berjalan di 2400 MT/s | Sama; profil XMP sebaiknya diaktifkan |
| Penyimpanan | NVMe 512 GB berisi Windows 10 Pro, dalam mode AMD RAID. Partisi GPT: EFI 100 MB, MSR 16 MB, C: ±476 GB (±209 GB kosong), Recovery 546 MB di ujung disk. Tidak ada ruang kosong di luar partisi | Mode AMD RAID dimatikan di kedua jalur (SATA Mode `AHCI`, NVMe RAID mode `Disabled`). Jalur A: Windows 10 tetap, C: dikecilkan sekitar 150 GB. Jalur B: SSD dikosongkan, Windows 11 dipasang di partisi sekitar 325 GB. Sisa sekitar 150 GB untuk Fedora dan disk VM, lihat [panduan dual boot](PANDUAN-DUALBOOT.md) |
| Windows | Windows 10 Pro 22H2 (build 19045). BitLocker mati, Fast Startup mati, hibernasi masih aktif (`hiberfil.sys` ada) | Jalur A: Windows 10 Pro yang sama, hibernasi dimatikan. Jalur B: Windows 11 Pro 26H2 baru, Fast Startup dan hibernasi dimatikan |
| Firmware | UEFI, Secure Boot aktif, TPM 2.0 firmware, virtualisasi (SVM) aktif | UEFI dan Secure Boot tetap aktif; fTPM di-reset saat ganti CPU. Ditambah IOMMU `Enabled`, iGPU `UMA_AUTO` sebagai adaptor utama (`Int Graphics (IGD)`), XMP aktif, Fast Boot dan Re-Size BAR mati |
| Monitor | 1920×1080, 144 Hz | Sama, dicolok ke port video motherboard (iGPU) |

Dampak langsung untuk blueVM:

- GPU passthrough butuh Linux yang terpasang langsung di PC ini. WSL di Windows hanya bisa dipakai untuk tes unit dengan test driver.
- Installer Linux tidak boleh menulis ke SSD selama mode AMD RAID aktif. Linux melewati driver RAID AMD dan melihat disk mentahnya, dan installer Fedora hanya mengenal format RAID Intel IMSM dan DDF.
- Ada petunjuk bahwa Windows berada di dalam *array* RAIDXpert2, bukan di disk *legacy*. Ukuran disk yang dilaporkan Windows (511.493.275.648 byte) sekitar 588 MiB lebih kecil dari SSD 512 GB standar (512.110.190.592 byte), dan selisih seperti itu cocok dengan ruang metadata array. Data anggota array dimulai di posisi yang bergeser, jadi Windows tidak bisa dipindah ke mode NVMe biasa dengan trik Safe Mode dan harus dipasang ulang. Ini perlu dipastikan dengan pengecekan read-only dari Fedora Live.
- BIOS P4.00 sudah mendukung Ryzen 5 5500GT (minimal P3.20), jadi tidak perlu update BIOS.
- RTX 3070 Ti dipasang di slot PCIE1 (x16 paling atas, tersambung ke CPU). Dengan 5500GT slot ini berjalan PCIe 3.0 x16. Pengukuran pada RTX 3080 menunjukkan selisih performa game sekitar 0–2%.
- Port video motherboard hanya HDMI 2.1 dan D-Sub, tanpa DisplayPort. Monitor untuk host dicolok ke HDMI.
- Laporan pengguna board serupa menunjukkan GPU di slot CPU biasanya berbagi IOMMU group dengan "PCIe Dummy Host Bridge" dan GPP bridge. Host Check sekarang menganggap susunan itu aman (temuan review HC-4, sudah diperbaiki dan diuji dengan data sintetis).
- CPU 6 core/12 thread dengan satu cache L3 membuat perencana CPU memakai strategi default: VM mendapat 5 core/10 thread, dan host menyimpan core 0.
- Monitor 1080p berarti shared memory Looking Glass 32 MB.

## Rencana kerja sampai pindah ke Fedora

Keputusan pemilik (21 Desember 2026, pagi): semua yang bisa dikerjakan di PC ini (Windows + WSL) diselesaikan dulu, lalu pekerjaan berlanjut di Fedora.

**Diubah pemilik di hari yang sama:** pindah ke Fedora segera setelah gelombang yang sedang berjalan selesai dan lolos verifikasi penuh. Alasannya: sisa Fase 4 (S2–S13) memakai alat Fedora asli (grubby, dracut, lsinitrd, hook libvirt, SELinux) yang di WSL hanya bisa ditiru; di Fedora tes berjalan langsung tanpa WSL; jendela wizard GTK bisa dicoba di layar sungguhan; dan uji GPU passthrough pertama bisa mulai lebih cepat. Cara kerja juga dipercepat: uji mutasi dibatasi pada logika yang paling berisiko, dan pemeriksa kedua hanya dipanggil untuk temuan besar.

Diselesaikan di Windows/WSL sebelum pindah:

- [x] Gelombang 2a: W0 (`managed='no'` dan sisa temuan profil), perbaikan W1, perbaikan W3. Selesai 21 Desember 2026: verifier ulang menyatakan 30 dari 30 butir terpenuhi, dengan 5 nit (RV-1 sampai RV-5, lihat [Bug dan temuan review](#bug-dan-temuan-review)). Gerbang koordinator untuk bagian ini lolos (lihat tabel hasil verifikasi).
- [x] Fase 4 S1: kerangka `bluevm-host`, perintah `check`, wrapper root, polkit, tmpfiles, tes registrasi. Selesai 21 Desember 2026: verifier keamanan dan verifier tes tidak menemukan blocker atau major, semua temuan minor dan nit ditangani, dan gerbang koordinator lolos setelah perbaikan HERM-1-LOG (lihat tabel hasil verifikasi). Status: lulus tes sintetis; `pkexec` dan `check` di Fedora asli belum dijalankan.
- [x] Putaran rancangan Fase 4 untuk 6 temuan minor terakhir: selesai tanpa blocker atau major tersisa. Sisa 5 minor dan 19 nit dibawa ke bagian implementasinya di Fedora ([bagian 19.6 rancangan](rancangan/FASE4-BLUEVM-HOST.md#196-open-after-the-seventh-verification)).
- [x] Verifikasi penuh koordinator setelah semuanya digabung, lalu PROGRESS dan ARSITEKTUR diperbarui (`managed='no'`, kontrak HostFS, lokasi file `bluevm-host`). Selesai 21 Desember 2026. Gerbang pertama menemukan HERM-1-LOG (lihat [Bug dan temuan review](#bug-dan-temuan-review)); setelah perbaikannya, gerbang ulang lolos (lihat tabel hasil verifikasi).
- [x] Dokumen serah-terima [PINDAH-KE-FEDORA.md](PINDAH-KE-FEDORA.md): cara memindahkan repo, paket yang perlu dipasang, perintah tes, catatan untuk sesi Claude berikutnya, dan urutan uji hardware pertama. Ditulis dari dua riset bersumber (100 fakta), lalu direview untuk akurasi (5 major, 8 minor, 11 nit) dan kejelasan (3 major, 16 minor, 15 nit). Semua temuan diterapkan lewat penulisan ulang. Yang paling penting: push pertama butuh login GitHub pemilik dan izin `workflow`, perintah `sudo` dijalankan pemilik sendiri di terminal, ada titik beku setelah laporan akhir di Windows, dan butir checklist §19.6 diperbaiki sebelum uji hardware. Verifikasi ulang (21 Desember 2026): dari 32 temuan lama tingkat major dan minor, 31 terbukti beres dan 1 baru sebagian lalu ditutup, tidak ada blocker atau major baru, dan 10 minor baru serta nit-nitnya diperbaiki (dokumen 950 baris). Tiga butir di file lain diterapkan koordinator: panduan dual boot (Tahap 1.1 langkah 6, 6B.2 langkah 1, Tahap 9 langkah 2) dan README (push ke `bluevm`, catatan CB-7 sebelum merge upstream). Ditautkan dari README dan panduan dual boot.
- [x] Commit ke branch `bluevm` dan push ke GitHub. Commit `49d87bb62` (22 Desember 2026) ada di `origin/bluevm`, dipastikan dari Fedora dengan `git fetch`.
- [x] Catatan titik beku (21 Desember 2026) di bagian atas dokumen ini: setelah laporan akhir koordinator, folder blueVM di Windows tidak diubah lagi ([PINDAH-KE-FEDORA 2.3](PINDAH-KE-FEDORA.md#23-titik-beku-folder-bluevm-di-windows-tidak-diubah-lagi)).

Dikerjakan di Fedora (setelah pindah):

- [x] Menyiapkan lingkungan pengembangan dan menjalankan semua tes untuk mencatat baseline Fedora. Selesai 22 Desember 2026 sebagai pengguna biasa, tanpa sudo (Python 3.15.0, libvirt 12.6.0, pytest 9.1.1): seluruh pytest **1804 lolos, 0 gagal, 3 dilewati**; 1191 tes blueVM lolos di backend libxml2 dan etree. Kelima kegagalan lingkungan di WSL tidak muncul di sini.
  - `tests/test_dist.py`: 4 lolos (termasuk appstream), 1 gagal. `test_validate_pot_strings` gagal karena gettext 1.0 memperingatkan URL di dalam teks terjemahan `ui/createvm.ui` dan `virtinst/virtinstall.py`. Keduanya file upstream yang tidak diubah; tidak ada peringatan untuk file blueVM.
  - `meson test`: codespell dan pytest lolos. pylint 4.0.10 gagal hanya di `tests/uitests/lib/_node.py` (3) dan `virtManager/lib/testmock.py` (2), keduanya file upstream.
  - Uji isolasi HERM-1 dengan `HOME` sementara: tidak ada file yang ditulis ke home. `meson install`: `bluevm-host` mode 755, kebijakan polkit dan tmpfiles 644.
  - Black 25.1.0 dan ruff 0.12.0 berjalan di Python 3.15.
- [x] Pengaturan BIOS PC acuan, diperbaiki pemilik dan **terverifikasi di hardware nyata** 22 Desember 2026 (BIOS P4.00, kernel 7.2.11, libvirt 12.6.0, QEMU 11.1.2). Sebelumnya IOMMU, iGPU, dan Secure Boot mati. Sekarang:
  - IOMMU aktif dengan 5 group, Secure Boot aktif, SELinux enforcing.
  - iGPU `07:00.0` (1002:1638, `amdgpu`) menjadi `boot_vga` dan memegang monitor, dengan memori 512 MB. MemTotal 32.201.008 KiB.
  - RTX 3070 Ti `01:00.0` (10de:2482, `nouveau`) dan audionya `01:00.1` (10de:228b) satu group hanya dengan dummy host bridge dan GPP bridge.
  - Kedua SSD NVMe, SATA, LAN, dan USB chipset berada dalam satu IOMMU group; dua kontroler USB dari CPU segroup dengan iGPU. Jadi tidak ada SSD, LAN, atau kontroler USB yang bisa diserahkan ke VM sendiri-sendiri. USB untuk VM harus lewat passthrough per perangkat.
  - Berbeda dari rencana: Fedora terpasang di SSD NVMe terpisah berukuran 119 GB (sisa sekitar 107 GB). SSD 512 GB berisi satu partisi yang formatnya tidak dikenali Fedora, dan tidak disentuh.
- [x] Data uji hardware acuan dari XML node device asli: `tests/data/testdriver/bluevm-b550.xml` (35 perangkat PCI, tanpa nomor seri) dan `test_reference_pc_real_devices`. Capabilities CPU asli memberi rencana pin yang sama dengan fixture `amd-6c12t-apu.xml`. `bluevm-ref.xml` dan `reference_host()` masih memakai placeholder untuk NVMe, USB, dan LAN; `bluevm-amd.xml` tetap dipakai sebagai kasus sintetis.
- [~] Fase 3: W2 (model pembuatan VM), W4 (jendela wizard), W1b (perlindungan disk), dan W5 (tab Setup) selesai; W6 (panduan wizard) menyusul.
- [ ] Fase 4: S2–S12 sesuai urutan rancangan, lalu S13 dari rekaman alat asli.
- [x] Host Check di host asli, 22 Desember 2026, sebagai pengguna biasa lewat polkit: **11 dari 11 OK, terverifikasi di hardware nyata**, lewat `./bluevm-host check` (exit 0) dan di halaman **Host Check** aplikasi yang dibuka pemilik (commit `9de45d79e`, tangkapan layar diperiksa: semua ikon hijau, "No problems found."). Temuan: hasilnya "No problems found" padahal RTX masih dipegang `nouveau`, sehingga VM `managed='no'` belum bisa menyala. Cek `gpu-binding` menyusul di S5 untuk `bluevm-host check`; di halaman aplikasi baru tampil lewat S10 (bagian 4.4 dan 9.3 rancangan), jadi S10 tidak lagi dianggap sekadar pelengkap. Teks "libvirt loads it when the VM starts" pada cek vfio-pci, yang tidak lagi tepat sejak W0, sudah dihapus.
- [ ] Verifikasi sisa `bluevm-host` di host asli, lalu uji passthrough pertama (lihat [panduan dual boot, Tahap 9](PANDUAN-DUALBOOT.md#jangan-pasang-driver-nvidia-di-fedora)). Butir checklist di bagian 19.6 rancangan Fase 4 (R7-H-03 untuk F.3, R7-H-04, R7-H-05, R7-H-10) sudah diperbaiki 22 Desember 2026, sekalian disesuaikan dengan PC asli: SSD Fedora terpisah, nama NVMe yang bisa bertukar, dan pengguna yang bukan anggota grup `libvirt`. Pemeriksa independen lalu menemukan 1 blocker, 5 major, 8 minor, dan beberapa nit di checklist itu; blocker dan 2 major berasal dari penyesuaian tadi. Yang terberat: langkah E.7 menyuruh mendefinisikan VM uji yang memegang SSD Fedora sebagai disk yang bisa ditulis. Semuanya sudah diperbaiki ([bagian 19.7](rancangan/FASE4-BLUEVM-HOST.md#197-changes-after-the-review-of-the-hardware-checklist)): SSD tidak pernah lagi masuk ke VM uji yang didefinisikan, entri rescue dicoba sebelum `setup-vfio`, VM uji dan syarat disknya disebut jelas, dan bagian I (uji yang bisa membekukan desktop) dilewati kecuali diminta. Pemeriksa yang sama lalu mengecek perbaikannya: ke-16 temuan tertutup, tanpa blocker atau major baru; sembilan catatan kecilnya (5 minor, 4 nit) juga sudah diterapkan. Baru bagian A yang sudah dijalankan; bagian B sampai J menunggu perintahnya selesai dan pemilik di depan PC.
  - [x] Bagian A [checklist hardware](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host) (keadaan awal, hanya membaca) dijalankan sebagai root dengan izin pemilik, **terverifikasi di hardware nyata** 23 Desember 2026 (BIOS P4.00, kernel 7.2.11, libvirt 12.6.0, QEMU 11.1.2). `bluevm-host check` sebagai root: 18 OK, 1 informasi, exit 0, tanpa pemeriksaan yang tertunda. Yang menentukan langkah berikutnya:
    - Boot: satu kernel dan satu entri rescue dengan versi kernel yang sama; entri default indeks 0; `GRUB_DEFAULT=saved`; menu GRUB tersembunyi (`menu_auto_hide=1`); `/etc/kernel/cmdline` ada; tidak ada UKI. `/boot` 2 GB dengan sisa 1,4 GB; initramfs kernel 162 MB.
    - RTX masih dipegang `nouveau` dan `snd_hda_intel`, dan beberapa aplikasi desktop sedang membuka node DRM-nya. Ini menguatkan D-01: kartu tidak boleh dilepas selagi desktop berjalan.
    - Initramfs berisi `nouveau` dan belum berisi `vfio`. Tidak ada berkas di `/etc/modprobe.d` atau `/etc/dracut.conf.d` yang menyebut `vfio-pci`, jadi temuan VFIO-IDS tidak menghalangi PC ini.
    - `/etc/libvirt/hooks` belum ada. `virtqemud_t` termasuk domain permissive bawaan kebijakan SELinux Fedora 45. Tidak ada VM di libvirt sistem, dan pool huge page kosong.
    - Belum dikerjakan dari bagian A: `getsebool -a`, `sesearch` (setools tidak terpasang), dan memori dalam keadaan desktop kosong.
- [ ] Fase 5 (Looking Glass), bagian Fase 6 yang bisa dites, dan Fase 7 (paket RPM, dokumentasi pengguna).
- [ ] Instalasi Windows 11 lewat wizard, driver resmi NVIDIA, Looking Glass, dan validasi Secure Boot/TPM/VBS/HVCI. Setelah driver NVIDIA terpasang di Windows, ulangi [checklist hardware](rancangan/FASE4-BLUEVM-HOST.md#14-manual-validation-checklist-for-the-owners-fedora-45-host) bagian F langkah 2 dan 4 (H-10): baru di situ terlihat apakah kartunya tetap sehat setelah VM dimatikan.
  - [x] Kedua ISO sudah diunduh pemilik dan diperiksa (22 Desember 2026, hanya dibaca). Windows 11 26H2, build 26300.9457, x64, English (US), 11 edisi termasuk Home dan Pro, SHA-256 `bd4307df32bc8af33b39ccecb1174aeb345386630f89a2b86c7a4e36b55ea650`: cocok dengan nilai yang dikutip situs pihak ketiga, dan pemilik sudah mencocokkannya dengan tabel resmi Microsoft di halaman unduhnya. virtio-win 0.1.302, SHA-256 `303f7ae40dad495d6ae474fdc571df58958a4dbc5c37a522d80f9a203867949d`: Fedora tidak menerbitkan checksum untuk ISO-nya, jadi 43 potongan 1 MiB yang tersebar di seluruh berkas dibandingkan dengan server lewat HTTPS, semuanya sama. blueVM dan libosinfo mengenali keduanya.
  - Keduanya ada di `~/Downloads`. Folder pribadi di Fedora tertutup untuk pengguna lain (mode 0700), jadi QEMU belum bisa membacanya; wizard menawarkan izinnya di langkah pemeriksaan akses (bagian 3.6 rancangan wizard).

## Pekerjaan yang sedang berjalan: batch Fase 1–3

Dimulai 20 Desember 2026. Semua tes memakai test driver libvirt dan data sintetis. Tes dan kode blueVM tidak membaca hardware PC. Data [hardware acuan](#hardware-acuan) diperiksa terpisah secara read-only atas izin pemilik. Celah di pengaman tes yang mencegah pembacaan host asli (HERM-1) sudah diperbaiki dan diuji ulang pada 21 Desember 2026: 332 tes blueVM dijalankan setelah `tests/test_urls.py` menghapus `VIRTINST_TEST_SUITE`, dan tidak ada file host yang dibaca. Satu tes bentrok dengan plugin pengaman; lihat tabel verifikasi. Celah kedua, HERM-1-LOG (tes `bluevm-host` menulis log ke home asli dalam sesi yang sama), ditemukan dan diperbaiki 21 Desember 2026.

- [x] Fondasi:
  - Paket `virtinst/bluevm/` dan `virtManager/bluevm/` beserta `meson.build` masing-masing.
  - Titik sambung `# blueVM:` di `virtinst/meson.build`, `virtManager/meson.build`, `ui/meson.build`, dan `po/POTFILES`.
- [x] Utilitas `cpulist.py` (parsing daftar CPU) dan `hostfs.py` (akses file host yang bisa diarahkan ke folder palsu saat tes).
- [x] `detect.py`: deteksi GPU dan IOMMU group.
- [x] `topology.py` dan `plan.py`: topologi CPU host, pembagian RAM, dan CPU pinning.
- [x] `hostcheck.py`: logika Host Check.
- [x] `profile.py`: pembuat XML VM standar.
- [x] UI GTK: menu blueVM, jendela blueVM per koneksi, dan halaman Host Check yang berjalan di thread latar.
- [x] Review adversarial seluruh hasil oleh 6 reviewer independen. Dimensinya: deteksi dan Host Check, topologi dan perencana, XML profil, UI, tes yang tidak menyentuh host asli dan batasan cakupan, serta konvensi upstream dan build. Tiap temuan diuji ulang oleh verifier.
  - Hasil: 40 temuan, semuanya dikonfirmasi verifier. 11 minor, 29 nit, tidak ada yang berat.
  - Daftarnya ada di [Bug dan temuan review](#bug-dan-temuan-review).
- [x] Perbaiki temuan review dan bug yang sudah diketahui (lihat [Bug dan temuan review](#bug-dan-temuan-review)). Dikerjakan 4 agen perbaikan, lalu digabung dan diverifikasi ulang oleh agen integrasi. Yang tersisa: CB-7, yang butuh keputusan pemilik, dan bug upstream, yang perbaikannya dikirim ke upstream.
- [x] Verifikasi penuh, 20 Desember 2026 (hasilnya di tabel di bawah):
  - Seluruh pytest: hanya 5 kegagalan lingkungan, sama dengan baseline.
  - Cakupan `XMLProperty`: semua properti blueVM tersentuh tes. `tests/test_checkprops.py` upstream hanya gagal pada properti upstream yang dites oleh 2 tes yang dilewati di libvirt 12.0.0.
  - `meson setup` dan `meson install`.
  - `tests/test_dist.py` untuk file `.ui` dan pot.
  - Lint semua file blueVM. `meson test` pylint hanya gagal di file upstream yang tidak diubah.
  - Smoke test UI dengan screenshot.
- [x] Perbaikan temuan review ulang dan verifikasi ulang penuh, 21 Desember 2026: UI-COLLECT, PROF-FMT, PROF-RBD, dan UI-WIRING selesai. HOSTFS-SYMLINK baru sebagian (lihat [Bug dan temuan review](#bug-dan-temuan-review)).
- [x] Ronde 2: perbaikan temuan verifier (P1–P4, U1/U2, H1–H5), lalu verifikasi ulang. Semua item diverifikasi verifier terpisah (H1 dan H5 sebagian). Verifikasi penuh koordinator, 21 Desember 2026: seluruh pytest 1027 lolos dengan hanya 5 kegagalan lingkungan yang sudah dikenal; 420 tes blueVM lolos di kedua backend XML; 400 lolos tanpa GTK; cakupan `XMLProperty` blueVM 6 dari 6; HERM-1 dengan 420 tes tanpa satu pun pembacaan host asli; `test_dist`, `meson setup`/`install`, dan lint 22 file bersih.
- [x] Ronde 3: perbaikan temuan minor dan nit murah dari verifier ronde 2 (R3-P, R3-U, R3-H), lalu verifikasi ulang. Ketiga verifier terpisah menyatakan semua 17 item diperbaiki. Verifikasi penuh koordinator, 21 Desember 2026: seluruh pytest 1103 lolos dengan hanya 5 kegagalan lingkungan yang sudah dikenal; 496 tes blueVM lolos di kedua backend XML; 470 lolos tanpa GTK; cakupan `XMLProperty` 6 dari 6; HERM-1 496 lolos dengan 0 `HostFS` di root asli dan 0 pembacaan; HERM-2 0 `HostFS`; `test_dist`, registrasi, `meson setup`/`install`, dan lint 22 file bersih; `meson test` pylint hanya gagal di file upstream yang sama seperti sebelumnya.
- [x] Ronde 4: 2 temuan minor dan 13 nit dari verifier ronde 3 (lihat [Bug dan temuan review](#bug-dan-temuan-review)), dikerjakan bersama gelombang implementasi pertama dan diverifikasi verifier terpisah. Sisa temuan verifier ronde 4 dibawa ke gelombang 2: 1 minor dan 3 nit profil ke W0, 4 nit `hostfs.py` ke S1. Keduanya ditutup di gelombang 2a dan S1 (21 Desember 2026).
- [x] Gelombang implementasi 1 (W1, W3, R4-P, R4-H), 21 Desember 2026. Setiap bagian langsung diperiksa verifier terpisah yang mencoba membantah hasilnya, dengan uji mutasi di salinan scratch. Verifikasi penuh koordinator setelah gelombang ini: seluruh pytest 1376 lolos dengan hanya 5 kegagalan lingkungan yang sudah dikenal; 769 tes blueVM lolos di kedua backend XML; 721 lolos tanpa GTK; cakupan `XMLProperty` 6 dari 6; HERM-1 769 lolos dengan 0 `HostFS` di root asli dan 0 pembacaan; HERM-2 0 `HostFS`; `test_dist`, registrasi, `meson setup`/`install`, dan lint 27 file bersih; `meson test` pylint hanya gagal di file upstream yang sama seperti sebelumnya.
- [x] Pemeriksaan hardware PC secara read-only (lihat [Hardware acuan](#hardware-acuan)).
- [x] Riset fakta hardware acuan: Ryzen 5 5500GT, RTX 3070 Ti, ASRock B550 Pro4, KVM di host AMD, dan cara memasang Fedora di samping Windows yang memakai mode AMD RAID. Hasilnya: 5 agen riset, setiap fakta dilengkapi sumber dan tingkat keyakinan. Ringkasannya ada di [Hardware acuan](#hardware-acuan).
- [x] Riset tambahan untuk panduan dual boot: installer Fedora 45 (37 fakta), Secure Boot 2026 (27 fakta), ganti CPU dan persiapan Windows (36 fakta), instal ulang Windows 11 (47 fakta), serta driver dan sisa metadata AMD RAID (31 fakta). Layar konfirmasi installer Fedora 45 juga dicek langsung di kode sumbernya (anaconda-webui tag 90).
- [x] Panduan dual boot untuk pemilik (orang awam): [PANDUAN-DUALBOOT.md](PANDUAN-DUALBOOT.md). Semua tahap sudah ditulis, termasuk Jalur A (Windows 10 dipindah ke mode biasa) dan Jalur B (instal ulang Windows 11). Review oleh 5 reviewer independen, lalu setiap temuan dicoba dibantah oleh verifier terpisah:
  - [x] Kejelasan bahasa: 20 temuan terverifikasi diterapkan (1 dibantah), ditambah 1 temuan yang terlewat reviewer: Fast Boot harus mati sebelum menyalakan flashdisk. Contohnya: cara mengetik perintah dari HP, cara memakai BIOS, langkah membongkar CPU dan GPU yang aman, perkiraan waktu, dan label "hari ini/besok" diganti "hardware lama/baru".
  - [x] Keamanan data: 9 temuan terverifikasi diterapkan (1 dibantah karena sudah diperbaiki). Dua yang kritis: uji masuk Windows dengan password tanpa internet sebelum Safe Mode (urutan 1.2 dan 1.3 ditukar), dan cek kelengkapan backup sebelum Jalur B menghapus SSD.
  - [x] Ketepatan fakta: 23 temuan, semuanya terkonfirmasi (5 sebagian, dengan koreksi verifier). Yang belum tercakup perbaikan sebelumnya diterapkan sebagai 40 suntingan, misalnya: putusan Jalur A/B kini mensyaratkan baris `Units` 512 byte dan menyuruh berhenti (bukan Jalur B) kalau `cannot open /dev/nvme0n1`; pengaturan BIOS Tahap 5 disimpan dalam dua putaran (XMP terpisah); cek IOMMU lewat `ls /sys/kernel/iommu_groups` karena perintah daftar group mencetak `Grup *:` saat IOMMU mati; peringatan `/boot/efi` pindah ke Layar 3 installer dan tombol **Install** ada di kiri bawah (sesuai kode anaconda-webui 90); Clear CMOS tanpa jumper cap, dengan lampu Post Status Checker; langkah CSM/Secure Boot setelah reset; kabel daya GPU dan aturan watt PSU; cadangan kalau flashdisk Windows 11 ditolak Secure Boot; PIN ternyata bisa dipakai di Safe Mode, jadi teks "hanya password" dikoreksi; dan pilihan ESU Windows 10 (sampai 12 Oktober 2027) atau upgrade ke Windows 11 untuk Jalur A.
  - [x] Konsistensi antardokumen: 7 temuan terverifikasi diterapkan di ROADMAP, ARSITEKTUR, PROGRESS, dan panduan. Contohnya: GPU dipegang `nouveau` sebelum VFIO (mitigasi GNOME dan `/dev/dri` dipindah ke uji passthrough pertama), kabel monitor kedua ditunda sampai VFIO siap, hitungan RAM host untuk UMA 512 MB sampai 2 GB, langkah baru di Tahap 7 untuk memotret memori iGPU, tabel Hardware acuan yang kini sesuai Jalur A/B, komentar XML GPU yang sesuai aturan slot, dan checkbox ROADMAP Fase 0 yang dikembalikan menjadi rencana.
  - [x] Versi HP: halaman privat di akun claude.ai pemilik, dibuat dari panduan ini. 116 anchor, 69 tautan internal tanpa anchor yang hilang, 54 alamat web bisa diklik, dan checklist bisa dicentang. Halaman diperbarui setiap kali panduan berubah.
  - Pemeriksa tautan: 111 tautan relatif di 6 file, 0 rusak.
- [x] Fokuskan dokumentasi ke hardware acuan. Sudah ditulis:
  - ARSITEKTUR.md: bagian baru [Hardware acuan](ARSITEKTUR.md#hardware-acuan), contoh XML target untuk 5500GT (10 vCPU, pin per pasangan SMT, `emulatorpin` di CPU 0 dan 6), dan tabel RAM yang memperhitungkan memori iGPU.
  - ROADMAP.md: catatan prioritas hardware, penilaian group dengan dummy host bridge (HC-4), `amd_iommu=on` yang tidak valid, data uji hardware acuan, dan catatan MOK untuk Fase 6.
  - README.md: status terbaru dan tautan ke PROGRESS.md serta panduan dual boot.
  - Checklist pemasangan hardware baru menjadi bagian dari panduan dual boot.

  Pemeriksa tautan Markdown (aturan anchor GitHub) memeriksa 64 tautan relatif di README.md dan keempat dokumen `docs/`: 0 rusak. Isi dokumen ini ikut direview bersama panduan dual boot.
- [x] Fixture dan tes untuk hardware acuan: topologi 6 core/12 thread, iGPU Cezanne, dan RTX 3070 Ti.
  - [x] Bagian CPU: `tests/data/bluevm/caps/amd-6c12t-apu.xml` dan `test_bluevm_plan_reference_cpu`. Hasilnya: VM di CPU 1–5 dan 7–11 (5 core/10 thread), host dan `emulatorpin` di CPU 0 dan 6, RAM VM 24 GiB tanpa peringatan. Fixture ini mengasumsikan UMA sekitar 512 MB (MemTotal 32.559.108 KiB). Di PC asli `UMA_AUTO` memang 512 MB (MemTotal 32.201.008 KiB, 22 Desember 2026), dan capabilities aslinya memberi rencana pin yang sama.
  - [x] Bagian GPU: susunan IOMMU group platform AMD diuji dengan `tests/data/testdriver/bluevm-amd.xml`. Isinya dummy host bridge tanpa driver, GPP bridge, dan dua fungsi GPU NVIDIA dalam satu group, ditambah iGPU AMD. Host Check menilai GPU itu siap. Fixture ini memakai ID produk karangan. Data dengan ID dan susunan asli PC acuan ada di `bluevm-b550.xml` sejak 22 Desember 2026.
- [x] Catat penyimpangan desain di ARSITEKTUR.md: bagian baru [Penyimpangan dari ROADMAP](ARSITEKTUR.md#penyimpangan-dari-roadmap), aturan IOMMU group di [Catatan GPU NVIDIA](ARSITEKTUR.md#catatan-gpu-nvidia), aturan pembuat XML profil di [Konfigurasi VM target](ARSITEKTUR.md#konfigurasi-vm-target), dan baris `tests/data/bluevm/<jenis>/` di tabel lokasi file (CB-6). Checkbox ROADMAP.md sengaja tidak dicentang, karena ROADMAP menyatakan checkbox-nya rencana, bukan status.
- [x] Commit ke branch `bluevm` dan push ke [repo GitHub pemilik](https://github.com/multi-moon-project/bluevm): commit `49d87bb62`, 22 Desember 2026.

Hasil verifikasi terakhir (21 Desember 2026, setelah gelombang 2a dan Fase 4 S1 digabung dan HERM-1-LOG diperbaiki). Semua baris dijalankan ulang sendiri oleh koordinator, kecuali baris yang diberi tanggal lain atau keterangan lain.

| Pemeriksaan | Hasil |
|---|---|
| `pytest tests/test_bluevm_*.py` | 1191 lolos: detect 29, fakes 59, gtkguard 7, hostcheck 63, hostcli 45, hostrun 142, plan 71, profile 344, provisioning 265, registration 25, ui 56, util 85 (termasuk parametrisasi) |
| Backend XML libxml2 dan etree | 1191 lolos di masing-masing backend |
| Tanpa GTK 3 (plugin scratch yang menyembunyikan GTK) | 1135 lolos. `tests/test_bluevm_ui.py` tidak dikoleksi, dan ringkasan pytest menyebut alasannya |
| Seluruh pytest (upstream + blueVM) | 1798 lolos, 5 gagal karena lingkungan (sama dengan baseline), 4 dilewati: 2 tes `test_cli` butuh libvirt yang lebih baru, dan 2 tes `test_checkprops` otomatis dilewati karena ada tes yang gagal |
| `tests/test_checkprops.py`, dipaksa jalan dengan plugin scratch yang hanya memaklumi 7 kegagalan dan lewatan lingkungan (20 Desember 2026) | Gagal hanya pada 7 properti XML dan 7 opsi CLI upstream (`--hostdev driver.iommufd` dan `--iommu driver.*`). Semuanya hanya dites oleh 2 tes `test_cli` yang dilewati karena libvirt 12.0.0 |
| Cakupan `XMLProperty` blueVM | 6 dideklarasikan, 6 tersentuh tes. Sejak S1 dicek plugin milik repo `tests/bluevm_propcheck.py`: 0 properti tidak terlacak, 0 tidak tersentuh |
| `tests/test_dist.py` | 4 lolos: file po, string pot tanpa peringatan xgettext, dan aturan `.ui` (GTK 3.22, nama ATK). Tes appstream tidak dijalankan karena `appstream-util` tidak terpasang |
| Pendaftaran file di `meson.build` dan `po/POTFILES` | Semua file `.py` dan `.ui` blueVM terdaftar. Tes registrasi gabungan `tests/test_bluevm_registration.py` (25 tes) lolos |
| `meson setup` dan `meson install` | Berhasil. Semua file blueVM ikut terpasang, termasuk `virtinst/bluevm/artifacts.py` (lihat [Butuh keputusan pemilik](#butuh-keputusan-pemilik)). Dengan prefix `/usr`: `bluevm-host` mode 755, kebijakan polkit dan entri tmpfiles mode 644, sama dengan tiga baris `%files` blueVM di `virt-manager.spec.in`; template `bluevm-host` terisi penuh, dan XML kebijakan polkit valid (9 aksi) |
| `meson test` | codespell lolos. pytest gagal hanya karena 5 kegagalan lingkungan. pylint gagal hanya di file upstream yang tidak diubah: modul dogtail dan pyatspi tidak terpasang, plus 2 peringatan di `tests/uitests/lib/_node.py` dan `virtManager/lib/testmock.py` |
| Lint: pylint, ruff 0.12.0, black 25.1.0, codespell | Bersih di 37 file jalur ini: `virtinst/bluevm/` (kecuali `artifacts.py`), `virtManager/bluevm/`, `ui/bluevm*.ui`, tes blueVM dan helper bersamanya (`tests/bluevm_*.py`), `tests/conftest.py`, `virtManager/manager.py`, `bluevm-host`, dan `data/bluevm/bluevm-host.in`. `artifacts.py` gagal ruff (9 baris lebih dari 100 karakter) dan black; file itu tidak diubah karena ditambahkan di luar jalur ini |
| Bit eksekusi `bluevm-host` di git | Belum bisa dicek: file itu belum masuk index git. Diatur saat commit dengan `git add --chmod=+x bluevm-host` |
| Pengaman host asli (HERM-1) | 1191 tes blueVM dijalankan setelah `tests/test_urls.py` menghapus `VIRTINST_TEST_SUITE`: semua lolos, 0 `HostFS` di root asli, 0 pembacaan file host asli |
| Home asli saat HERM-1 (HERM-1-LOG) | Sesi yang sama dengan `HOME` sementara dan `XDG_CACHE_HOME` dikosongkan: 0 file ditulis ke home. `/root/.cache/virt-manager` di WSL tidak ada. Saat tes berjalan, 419 tes di enam modul yang memakai fixture isolasi (fakes, hostcheck, hostcli, hostrun, registration, util) mendapat `VIRTINST_TEST_SUITE=1` dan cache per tes; 772 tes di enam modul lain berjalan tanpa keduanya (temuan F3, dibawa ke Fedora) |
| URI default libvirt (HERM-2) | Dengan `LIBVIRT_DEFAULT_URI=test:///default`, Host Check dan `HostTopology.from_conn` lewat URI kosong tidak membuat `HostFS` (0 kali) dan tidak membaca file host |
| Uji mutasi UI-WIRING (salinan scratch, repo tidak diubah; review ulang 21 Desember 2026) | 37 dari 37 mutasi tertangkap: 3 mutasi asli UI-WIRING dan 34 varian dari verifier |
| Smoke test UI di xvfb, hanya dengan URI test driver (20 Desember 2026) | 148 dari 148 cek lolos: menu, jendela dan menu File-nya, 12 hasil Host Check, status sibuk/gagal/nonaktif/menghubungkan, dan siklus hidup jendela. Tidak ada `HostFS` yang dibuat |

Uji mutasi gelombang 2a dan S1, di salinan scratch: verifier ulang gelombang 2a menangkap 87 dari 92 mutan (5 sisa: 1 batas `kept_workers()` yang terdokumentasi, dan 4 yang dicatat sebagai RV-1 sampai RV-3); agen S1 110 dari 111 (1 ekuivalen), dan setelah perbaikan S1 59 dari 59; verifier S1 21 dari 35 (keamanan) dan 21 dari 31 (tes), dengan semua sisa ditutup di perbaikan S1; HostFS 146 dari 150 (4 ekuivalen). Perbaikan HERM-1-LOG: agen 13 dari 13, verifier 16 dari 17 (1 ekuivalen dalam pemakaian fixture).

Uji mutasi gelombang implementasi 1, oleh verifier terpisah di salinan scratch: W1 56 dari 71 mutan tertangkap (3 ekuivalen, 12 celah tes yang dibawa ke perbaikan W1); W3 46 dari 54 (8 sisa dibawa ke perbaikan W3), dan 317 mutan agen W3 diperiksa ulang; profil 17 dari 21 mutan baru verifier (4 sisa dibawa ke W0); HostFS 145 dari 150, dan fuzz terhadap kernel tanpa pelanggaran.

Uji mutasi ronde 3 dijalankan agen perbaikan dan diulang oleh verifier terpisah di salinan scratch, bukan oleh koordinator: profil 198 dari 200 mutan tertangkap (2 lainnya ekuivalen); HostFS 99 dari 100 (1 ekuivalen), ditambah fuzz diferensial 2×1000 pohon direktori yang dibandingkan dengan perilaku kernel tanpa satu pun pelanggaran; tes UI semua daftar mutasi tertangkap. Semua ini tes sintetis, bukan verifikasi di hardware.

## Fase 0: Persiapan

- [x] Fork virt-manager dengan remote `upstream` (basis commit `12909e1ef`, setelah v5.1.0).
- [x] Buat repo blueVM sendiri dan push sebagai `origin`: https://github.com/multi-moon-project/bluevm, commit pertama `49d87bb62` (22 Desember 2026). Repo itu publik: bisa di-clone tanpa login.
- [x] Siapkan Linux untuk pengembangan: dipakai WSL2 Ubuntu 26.04 di Windows (bukan Fedora), dengan Python 3.14, libvirt 12.0.0, pytest, pylint, meson, dan xvfb. Ini cukup untuk tes dengan test driver.
- [x] Baseline tes upstream:
  - [x] pytest: 607 lolos, 5 gagal karena lingkungan (4 tes butuh program `cpio`, dan `test_debian`, karena symlink tersimpan sebagai file teks di checkout Windows; dibuktikan di Fedora 22 Desember 2026 dengan clone `core.symlinks=false`), 4 dilewati.
  - [x] `meson test`, dijalankan 20 Desember 2026 di tree blueVM: codespell lolos. pytest gagal karena 5 kegagalan lingkungan yang sama. pylint gagal hanya di file upstream yang tidak diubah blueVM: modul dogtail dan pyatspi tidak terpasang, plus 2 peringatan di `tests/uitests/lib/_node.py` dan `virtManager/lib/testmock.py`.
  - [x] Menjalankan aplikasi dari source dengan test driver, lewat smoke test UI di xvfb.
- [~] Pelajari kode upstream: sudah ada peta kode untuk node device, capabilities, pembuatan XML guest, infrastruktur tes, dan UI (jendela utama dan host). Alur `createvm.py` dan `addhardware.py` belum dipelajari secara mendalam.

## Fase 1: Kerangka kode blueVM

- [x] Subpaket `virtinst/bluevm/` dan `virtManager/bluevm/` dengan `meson.build`, didaftarkan lewat `subdir('bluevm')`.
- [x] Menu **blueVM** (di antara View dan Help) yang membuka jendela blueVM.
  - Menu disisipkan lewat kode Python saat aplikasi berjalan, bukan dengan mengedit `ui/manager.ui`, supaya merge dari upstream tetap ringan.
  - Titik sambung di `virtManager/manager.py` hanya 2 baris bertanda `# blueVM:`.
  - Jendela blueVM: satu jendela per koneksi, berisi tab (sekarang baru tab Host Check), dan menutup sendiri saat koneksinya dihapus.
- [x] File tes `tests/test_bluevm_*.py` pertama sudah berjalan.

## Fase 2: Deteksi hardware dan Host Check

- [x] Parsing `<iommuGroup>` dan kelas PCI lewat subclass di `virtinst/bluevm/detect.py`, tanpa mengubah `virtinst/nodedev.py`.
- [x] Klasifikasi GPU: NVIDIA (`0x10de`) dan iGPU (Intel `0x8086` atau AMD `0x1002`). Kelas PCI diambil dari `<class>`, dengan cadangan dari sysfs khusus untuk koneksi lokal.
- [x] Penilaian IOMMU group GPU, mengikuti aturan kernel VFIO (HC-4, lihat [Catatan GPU NVIDIA](ARSITEKTUR.md#catatan-gpu-nvidia)):
  - **Siap:** perangkat lain di group hanya bridge (PCI bridge, atau host bridge tanpa driver seperti "PCIe Dummy Host Bridge" di AMD), atau perangkat yang dipegang `vfio-pci` atau `pci-stub`. Perangkat lain tanpa driver tidak menghalangi, tapi diberi peringatan.
  - **Bermasalah:** ada perangkat yang dipakai driver host lain, atau perangkat yang tidak dikenal di group.
  - **Tidak ada:** IOMMU mati.
- [x] Logika Host Check dengan status OK / peringatan / error / info dan saran perbaikan. Pemeriksaannya:
  - KVM. Kalau QEMU untuk x86_64 belum terpasang, sarannya memasang QEMU.
  - Nested virtualization, yang dibutuhkan VBS/HVCI di Windows.
  - IOMMU dan modul `vfio-pci`.
  - Hugepages.
  - Firmware UEFI dengan Secure Boot (butuh libvirt 7.2 atau lebih baru), dan TPM 2.0.
  - SPICE untuk Looking Glass: grafis SPICE dan channel `spicevmc` di domcaps.
  - iGPU: ada driver dan menjadi primary display.
  - GPU NVIDIA dan IOMMU group masing-masing GPU NVIDIA. Kalau libvirt tidak memberi data PCI, hasilnya peringatan, bukan error "GPU tidak ada".
  - Kebijakan host lokal yang sama dengan perencana CPU (`hostfs.local_hostfs()`): file host hanya dibaca untuk koneksi lokal yang bukan test driver. `run_host_checks()` juga menerima `vmmConnection` dari UI.
  - Ringkasan status (`summarize()`) ada di modul yang sama tanpa GTK, untuk UI dan nanti `bluevm-host check`.
- [x] Data uji `tests/data/testdriver/bluevm-gpu.xml` (iGPU Intel, GPU NVIDIA siap, GPU NVIDIA kedua yang satu group dengan controller USB), `bluevm-noiommu.xml` (IOMMU mati), dan `bluevm-amd.xml` (platform AMD dengan dummy host bridge dan GPP bridge satu group dengan GPU NVIDIA, ID produk karangan).
- [x] Tes `tests/test_bluevm_detect.py` dan `tests/test_bluevm_hostcheck.py`. Host palsu dibuat di folder sementara. Sistem file asli tidak dibaca, juga saat tes upstream yang menghapus `VIRTINST_TEST_SUITE` ikut dijalankan dalam sesi yang sama (HERM-1 sudah diperbaiki).
- [x] Halaman **Host Check** di UI:
  - Tiap pemeriksaan tampil dengan ikon status, judul, detail, dan saran perbaikan. Pembaca layar mendapat nama dan deskripsi tiap baris.
  - Ada ringkasan status dan tombol **Run Again**. Ringkasan menyebut pemeriksaan yang tidak bisa diselesaikan, jadi "No problems found." hanya muncul kalau semua pemeriksaan OK.
  - Pemeriksaan berjalan di thread latar sehingga UI tidak macet, dan berjalan otomatis saat koneksi selesai tersambung kalau halamannya sedang terbuka.
  - Diuji dengan `tests/test_bluevm_ui.py` (logika UI tanpa widget sungguhan) dan smoke test dengan test driver di xvfb.
- [x] Verifikasi akhir di hardware baru, 22 Desember 2026 (Ryzen 5 5500GT, RTX 3070 Ti, kernel 7.2.11, libvirt 12.6.0): GPU, iGPU, IOMMU group, firmware, TPM, dan SPICE dinilai benar oleh `bluevm-host check` dan halaman Host Check.

## Fase 3: Wizard VM passthrough

- [x] `virtinst/bluevm/plan.py` dan `topology.py`:
  - Pembagian RAM: default 24 GB, seimbang 16 GB, hugepages 2 MB atau 1 GB.
  - CPU pinning dari `<host><topology>` dan cache L3. Intel hybrid: VM di P-core, host di E-core. AMD dengan beberapa domain L3 (CCD pada Zen 3 ke atas): VM di domain dengan L3 terbesar. Selain itu, termasuk AMD Zen/Zen+/Zen 2 (family 17h), host menyimpan core yang memuat CPU 0. Strategi bisa dipaksa lewat `plan_cpus(strategy=...)`.
  - Lewat koneksi remote atau test driver, P-core dan E-core tidak bisa dibedakan, jadi rencana untuk CPU Intel membawa peringatan.
- [x] `virtinst/bluevm/profile.py` membangun XML sesuai [konfigurasi VM target](ARSITEKTUR.md#konfigurasi-vm-target):
  - q35, UEFI dengan Secure Boot (kunci terdaftar), SMM, dan TPM 2.0 CRB.
  - `host-passthrough`, hugepages, vCPU pinning, dan `emulatorpin`.
  - Semua fungsi GPU sebagai hostdev `managed='no'` (O-W17, W0), juga pada kartu dengan lebih dari dua fungsi. libvirt tidak melepas GPU dari driver host saat VM start dan tidak mengembalikannya saat VM berhenti, jadi GPU harus sudah terikat ke `vfio-pci` sejak boot (D-01). Bila belum, libvirt menolak menyalakan VM (belum diverifikasi di hardware, H-10).
  - SPICE dan shared memory Looking Glass; video `none`, atau `vga` saat instalasi.
  - Input virtio dan `memballoon none`.
  - Perangkat default upstream yang tidak dibutuhkan tidak ditambahkan (usbredir, tablet, console, RNG, QXL, dan sound card default). Dengan Looking Glass, VM mendapat sound card ich9 dengan audio SPICE (PROF-8).
- [x] Opsi ISO Windows dan ISO virtio-win sebagai CD-ROM SATA di pembuat XML profil.
- [x] Pembuat XML profil tidak membuat atau mengubah storage pool (PROF-1). Path yang tidak ada ditolak dengan pesan sesuai jenis filenya (PROF-2). Kalau QEMU tidak mendukung SPICE, XML tidak dibuat (PROF-3). RAM di bawah 4 GiB, vCPU kurang dari 2, atau ISO Windows tanpa ISO virtio-win menghasilkan peringatan di `BlueVMGuest.warnings` (PROF-4, PROF-5).
- [x] Penanda `<metadata>` blueVM (`<bluevm:vm version="1" profile="..."/>`) yang bisa dibaca ulang. Atribut `profile` berisi `custom` kalau RAM VM tidak sama dengan ukuran preset, dan versinya dibaca dengan `marker_version()` (PROF-6, PROF-7).
- [x] Tes pembanding XML di `tests/data/bluevm/compare/`:
  - `profile-default.xml`: CPU 8 core/16 thread menjadi 14 vCPU, RAM 24 GB.
  - `profile-install.xml`: CPU hybrid menjadi 16 vCPU, RAM 16 GB, disk, dan 2 ISO.
  - Keduanya diterima oleh test driver libvirt, dan dites di kedua backend XML (PROF-9).
- [ ] Wizard di `virtManager/bluevm/`: pilih ISO, pilih profil, dan tampilkan ringkasan RAM, CPU, dan GPU sebelum VM dibuat. Catatan dari review:
  - [x] Rancangan final selesai 21 Desember 2026: [docs/rancangan/FASE3-WIZARD.md](rancangan/FASE3-WIZARD.md). Isinya model murni tanpa GTK (`virtinst/bluevm/wizard.py` dan `provisioning.py`), jendela wizard dan tab Setup GTK, serta provisioning yang bisa dilanjutkan setelah reboot (instalasi Windows, driver resmi NVIDIA/virtio, Looking Glass, validasi Secure Boot/TPM/VBS/HVCI yang dilaporkan pengguna, finalisasi perangkat). Sudah direview untuk keselamatan/UX dan kemampuan uji: 45 temuan, 43 diterima, 2 diterima sebagian. Butir T0, `compatibility.py`, dan opsi hidden KVM/vendor ID/SMBIOS/timing di ROADMAP Fase 3 tidak termasuk.
  - Urutan implementasi (status 21 Desember 2026):
    - [x] W0: hostdev GPU `managed='no'` (O-W17, disetujui pemilik 21 Desember 2026). Diimplementasikan dan lulus tes sintetis: setiap hostdev PCI dari setiap build profil memakai `managed='no'`, yaitu build default, instalasi, tanpa Looking Glass dan jaringan, koneksi remote, serta kartu empat fungsi di domain, bus, dan slot lain. XML yang disimpan test driver libvirt tetap `managed='no'`, juga XML live setelah start dan setelah stop. Kelima file pembanding (`profile-default.xml`, `profile-install.xml`, `wizard-install.xml`, `wizard-final.xml`, `wizard-final-direct.xml`) hanya berbeda di `managed`. Sisa temuan profil ronde 4 (F1-F4) ikut ditutup, dan temuan verifier W0 (1 minor, 4 nit) ditutup di perbaikan lanjutan gelombang 2a. Tes profil 278 menjadi 344. W0 dijalankan sebelum W2, bukan setelah W6 seperti di rancangan, supaya bagian berikutnya langsung dibangun di atas `managed='no'`. Penolakan start oleh libvirt saat kartu belum terikat ke `vfio-pci` belum diverifikasi di hardware (H-10).
    - [x] W1: inti provisioning (`provisioning.py`), murni tanpa GTK. Diimplementasikan dan lulus tes sintetis di gelombang 1 (214 tes; 50 mutan agen tertangkap). Verifier terpisah menemukan 2 major, 6 minor, dan 2 nit; uji mutasinya menangkap 56 dari 71 mutan. Dua major: tombol Start Over muncul pada VM yang diadopsi lewat **Set Up This VM** walaupun Windows sudah terpasang, sehingga TPM dan NVRAM bisa ikut terhapus; dan setelah **Restore Setup Display** pada VM adopsi, Finalize dan Restore hilang. Perbaikan W1 dan perbaikan lanjutannya (gelombang 2a):
      - Record adopsi tidak pernah mengizinkan Start Over.
      - Start Over hanya ditawarkan selama record hanya berisi langkah sebelum "Windows finished installing" (`start-install`, `boot-from-dvd`, `storage-driver`). Jadi tombol itu tidak muncul lagi setelah centang `windows-installed` dicabut sementara jawaban sesudahnya tetap ada, atau setelah Restore Setup Display.
      - `discard_vm` juga memeriksa record yang tersimpan di VM, sehingga record usang dari jendela lain tidak menghapus apa pun. Rollback Create tanpa record hanya menghapus VM tanpa record atau dengan record baru dari Create.
      - Restore Setup Display pada record tanpa layar setup menyimpan layar itu lebih dulu, jadi Finalize dapat mematikannya lagi.
      - Kesalahan apa pun saat post-check memicu rollback dengan satu `ActionError`.

      265 tes provisioning. Semua mutan W1 di bagian 6.8 rancangan, 12 mutan sisa verifier gelombang 1, dan 7 mutan sisa verifier perbaikan W1 tertangkap. Status: diimplementasikan dan lulus tes sintetis; belum diverifikasi di hardware. Sisa nit RV-3 dan RV-4 dicatat di [Bug dan temuan review](#bug-dan-temuan-review).
    - [x] W2: model pembuatan VM (`wizard.py`), murni tanpa GTK: fakta host, pemeriksaan tiap halaman, pratinjau, pembuatan VM dengan pembatalan, dan pencarian VM lain yang memakai file disk yang sama. Digabung 22 Desember 2026 dan lulus tes sintetis. Verifikasi independen menemukan 1 major (hanya di koneksi remote: `//` di alamat disk membuat VM lain yang memakainya tidak terlihat), 2 minor, dan 5 nit. Semuanya diperbaiki, dan pemeriksa kedua menyatakan semuanya tertutup. Tiga catatan kecil darinya dikerjakan di W1b. Belum dijalankan dengan libvirt atau QEMU asli.
    - [x] W1b: satu pencarian bersama untuk pemakai file disk (`diskusers.py`), supaya Start Over tidak menghapus disk yang masih dipakai VM lain (DISCARD-USERS di [Bug dan temuan review](#bug-dan-temuan-review)), dan tiga catatan kecil dari pemeriksaan W2. Digabung 23 Desember 2026 dan lulus tes sintetis. Verifikasi independen menemukan 1 major (Create bisa memakai disk yang baru saja dipakai VM lain sesudah pratinjau), 4 minor, dan 3 nit. Semuanya sudah diperbaiki, dan pemeriksa kedua mengulang percobaannya dengan 20 macam pemakai baru: tidak ada lagi VM yang dibuat di atas disk yang dipakai. Batas yang tersisa: VM yang dibuat program lain tepat sesudah pencarian terakhir tidak terlihat. Create juga menolak selama sebuah pool masih mencatat file yang sudah dihapus dengan tangan; pesannya menyuruh menyegarkan pool itu.
    - [x] W3: infrastruktur tes GTK (`tests/bluevm_gtkstub.py`, aturan di `tests/conftest.py`, `tests/test_bluevm_gtkguard.py`). Diimplementasikan di gelombang 1: tes UI 26 menjadi 48 tanpa satu pun tes lama yang dilemahkan, ditambah 5 tes penjaga tanpa GTK. Verifier terpisah: 21 dari 22 butir terpenuhi, 46 dari 54 mutan tertangkap, 3 minor dan 5 nit, semuanya soal kelengkapan tes (tidak ada bug produk). Dua ronde perbaikan W3 di gelombang 2a menutup semuanya: penjaga fungsi worker sekarang juga menangkap impor langsung dan salinan fungsi worker di modul GTK, dan widget pengganti mengikuti fakta GTK 3.24.52 dari probe Xvfb. Tes UI dan penjaga 63, lolos di kedua backend XML; uji mutasi agen 91 dari 92 tertangkap (1 sisa adalah batas closure yang terdokumentasi). Status: lulus tes sintetis; belum dijalankan di Fedora. Sisa nit RV-1 dan RV-2 dicatat di [Bug dan temuan review](#bug-dan-temuan-review).
    - [x] W4: jendela wizard (`virtManager/bluevm/wizard.py`, `ui/bluevm-wizard.ui`): lima halaman (periksa PC; nama, memori, dan CPU; berkas Windows dan disk; GPU dan layar; ringkasan) lalu Create, yang bertanya dulu dan tidak pernah menyalakan VM. Digabung 23 Desember 2026 dan lulus tes sintetis (128 tes jendela). Dicoba juga dengan GTK asli di layar virtual memakai test driver libvirt: setiap halaman, Fix Permissions, dan satu Create lengkap; itu pemeriksaan manual, bukan verifikasi hardware. Verifikasi independen tidak menemukan blocker atau major; keempat minor (tombol Tab hilang di halaman GPU, Enter di dialog Fix Permissions menghapus tombolnya, peringatan ukuran disk terlambat muncul, dua celah tes) dan ketiga nit sudah diperbaiki. Konfirmasi memakai dialog sendiri (`vmmBlueVMConfirm`), karena dialog upstream memotong teks setelah 512 karakter. Belum ada tombol yang membuka wizard; itu datang bersama W5.
    - [x] W5: tab Setup dan menu (`virtManager/bluevm/setup.py`, `ui/bluevm-setup.ui`): menuntun pemilik dari VM yang baru dibuat sampai Windows selesai dipasang, langkah demi langkah, dan memegang tombol Start. Semua syarat diperiksa ulang pada setiap Start; syarat yang belum terpenuhi tidak bisa dilewati. Start Over, Finalize, dan Restore Setup Display selalu bertanya dulu. Digabung 23 Desember 2026 dan lulus tes sintetis (148 tes jendela). Dicoba juga dengan GTK asli di layar virtual memakai test driver libvirt (13 skenario); itu pemeriksaan manual, bukan verifikasi hardware. Verifikasi independen tidak menemukan blocker atau major; keempat minor dan ketujuh nit (misalnya jawaban dari VM yang salah setelah koneksi putus, dan nama VM panjang yang melebarkan jendela) sudah diperbaiki. Teksnya menyebut `sudo bluevm-host setup-vfio` (S5) dan panduan wizard (W6), yang digabung menyusul. Belum dijalankan dengan libvirt atau QEMU asli.
    - [ ] W6: panduan wizard untuk pengguna dan pembaruan ARSITEKTUR.
  - Tampilkan peringatan dari `MemoryPlan.warnings`, `CPUPlan.warnings`, dan `BlueVMGuest.warnings`, serta tawarkan pilihan strategi CPU.
  - Pastikan QEMU bisa membaca disk dan ISO yang dipilih (`DeviceDisk.check_path_search` dan `fix_path_search`). `build_guest()` tidak melakukannya karena bisa mengubah ACL.
  - Di koneksi remote, disk dan ISO dipilih dari storage pool, karena path biasa ditolak.
- [ ] Uji nyata di hardware baru: Windows 11 boot dengan GPU NVIDIA dan driver resmi.

## Fase 4: Helper host `bluevm-host` dan hook libvirt

- [x] Rancangan rinci selesai 21 Desember 2026: [docs/rancangan/FASE4-BLUEVM-HOST.md](rancangan/FASE4-BLUEVM-HOST.md), dengan fakta platform bersumber di [docs/rancangan/FASE4-FAKTA-PLATFORM.md](rancangan/FASE4-FAKTA-PLATFORM.md). Fakta itu dicocokkan dengan alat Fedora 45 yang asli di container dan VM pada 22 Desember 2026, lalu diperiksa ulang oleh agen kedua: kedelapan temuan pentingnya terbukti (bagian 9 dokumen itu). Implementasi dan tesnya dikerjakan di Windows/WSL dengan root palsu dan perintah tiruan; uji di host Fedora asli menyusul setelah Fedora terpasang.
  - [x] Peta integrasi kode (cara upstream memasang program CLI, `HostFS`, Host Check, penanda metadata profil, konvensi tes) dan riset fakta platform dari sumber primer (parameter IOMMU, grubby/BLS di Fedora, pilihan pengikatan VFIO, hook libvirt, hugepages, polkit/pkexec, penulisan aman di `/etc`).
  - [x] Desain v1, termasuk keputusan D-01. Pilihannya: GPU passthrough diikat ke vfio-pci sejak boot lewat `modprobe.d` dan initramfs (perintah baru `setup-vfio`/`remove-vfio`), sehingga nouveau tidak pernah memegang kartu dan libvirt tidak perlu melepas driver saat VM menyala. `mutter-device-ignore` ditunda ke Fase 6 karena risikonya masih tinggi. Ditambah cek read-only driver tiap fungsi GPU dan node `/dev/dri`.
  - [x] Review keamanan operasi root (34 temuan, 1 blocker: pkexec bisa menjangkau `--connect`) dan review kemampuan uji (26 temuan), lalu revisi final v2. Semua 60 temuan punya tanggapan: 57 diterima, 3 diterima sebagian dengan alasan. Perubahan utama: opsi `--connect` dihapus (root hanya memakai `qemu:///system`), wrapper khusus untuk program yang berjalan sebagai root, guard di hook yang menolak VM memakai storage, keyboard, atau GPU tampilan milik host, serta cek SELinux tanpa pernah menyarankan mode permissive atau boolean.
  - [x] Verifikasi silang rancangan v2 (21 Desember 2026): apakah perbaikan tiap temuan benar-benar tertulis di teks rancangan, bukan hanya di tabel tanggapan. Hasilnya, rancangan belum siap diimplementasikan apa adanya:
    - Keamanan: 12 dari 21 temuan beres, 9 baru sebagian. Temuan baru yang serius: guard hook belum mengenali disk libvirt `type='nvme'`, yang bisa membuat libvirt mengambil seluruh kontroler NVMe tempat Fedora terpasang. Ada juga 7 temuan minor baru, misalnya keyboard Bluetooth yang belum dikenali sebagai input host.
    - Kemampuan uji: 4 dari 13 temuan beres, 9 baru sebagian (termasuk blocker T-01: pengaman `RealRunner` masih bisa terlewati). Ada 12 temuan baru, 5 di antaranya major.
  - [x] Revisi v3 untuk menutup 38 butir terbuka itu, lalu verifikasi ulang. Ketiga putaran dan putaran tindak lanjut selesai 21 Desember 2026: ke-38 butir beres, 4 minor sisa ronde 3 ditutup, dan rancangan diselaraskan dengan `managed='no'` (O-W17). Verifier putaran terakhir masih menemukan 6 minor, semuanya di bagian S3, S5, S7 dan checklist uji hardware (aturan "restart dulu" di cek #5 setelah rollback, urutan langkah checklist, kernel cadangan, catatan pratinjau rollback). Putaran rancangan berikutnya (dua putaran, selesai 21 Desember 2026) menutup keenam minor itu beserta temuan verifikasi keenam. Verifikasi ketujuh tidak menemukan blocker atau major, jadi review rancangan berhenti di sini sesuai aturan kecepatan. Sisa 5 minor dan 19 nit dicatat di [bagian 19.6 rancangan](rancangan/FASE4-BLUEVM-HOST.md#196-open-after-the-seventh-verification), masing-masing dengan bagian yang memperbaikinya (S2, S3, S5, S7, S11, dan checklist uji hardware). Kedua verifier memastikan bagian kontrak S1 sama persis dengan salinan yang dibekukan.
  - [x] Bagian rancangan yang dipakai S1 dinyatakan stabil, jadi S1 dimulai dari salinan rancangan yang dibekukan (21 Desember 2026).
- [ ] Implementasi per bagian, urutan penggabungan S1 → S2/S3/S6 → S5 → S7 → S8 → S4 → S9 → S12 → S11 (status 21 Desember 2026):
  - [x] S1: kerangka CLI, `bluevm-host check`, wrapper root, kebijakan polkit, entri tmpfiles, dan baris paket, bersama tes registrasi gabungan (Fase 4 dan wizard) dan 4 nit `hostfs.py` dari ronde 4. Selesai 21 Desember 2026 dan lulus tes sintetis: `check` dengan keluaran teks dan JSON (format 1) dan exit code 0, 4, atau 5; wrapper `/usr/bin/bluevm-host` dari template dengan `@PYTHON@ -IB`; kebijakan polkit 9 aksi `auth_admin`; `/usr/lib/tmpfiles.d/bluevm.conf`; dan tiga baris `%files`. Kontraknya tercatat di [ARSITEKTUR](ARSITEKTUR.md#kontrak-helper-host-dan-akses-file-host). `check` sudah dijalankan di Fedora asli (lihat S2); `pkexec` sungguhan belum. Sisa terbukanya ada di [Bug dan temuan review](#bug-dan-temuan-review).
  - [x] S2: inspeksi host read-only (`hostinspect.py`) dan tujuh cek inti (`setupcheck.py`: container, boot, parameter IOMMU, SELinux, Secure Boot, layanan libvirt, alat). Termasuk R7-T-02 dan R7-T-03 (alasan entri boot default tidak terbaca) dari [bagian 19.6 rancangan](rancangan/FASE4-BLUEVM-HOST.md#196-open-after-the-seventh-verification). Digabung 22 Desember 2026 dan lulus tes sintetis. Verifikasi independen tidak menemukan blocker atau major. Kelima minor (terutama saran cek parameter IOMMU di host yang tidak didukung) dan kelima nit sudah diperbaiki, dan pemeriksa kedua menyatakan semuanya tertutup. Empat nit baru darinya ikut dikerjakan di baris berikutnya. **Terverifikasi di hardware nyata 23 Desember 2026** bersama baris berikutnya, sebagai pengguna biasa lewat polkit dan dengan izin pemilik: `./bluevm-host check` memberi 17 OK, 2 informasi (boot butuh root untuk dibaca lengkap; pemilik tidak ada di grup `libvirt`, sesuai anjuran), exit code 0, tanpa keluaran galat. Sebagai root, hari yang sama: 18 OK, 1 informasi, exit code 0, tanpa pemeriksaan yang tertunda.
  - [x] Penyesuaian S1 dan S2 dengan alat Fedora 45 yang asli. Pada 22 Desember 2026 grubby, dracut, lsinitrd, modprobe, systemctl, restorecon, kunci rpm, pkexec, dan hook libvirt dicoba di container dan VM sekali pakai; PC acuan tidak diubah. Temuan terpenting ada di [S1-LINK](#bug-dan-temuan-review). Digabung 23 Desember 2026 dan lulus tes sintetis: grubby tiruan sekarang memberi keluaran dan isi berkas yang sama dengan grubby asli di ke-483 kasus rekaman (sebelumnya 268), dan 38 di antaranya diputar ulang di setiap tes. Pemeriksa independen tidak menemukan blocker atau major; satu minor dan dua nit diperbaiki, satu nit ditolak dengan alasan. Temuan untuk S3–S9 diteruskan ke bagian masing-masing. Baris **Host tools** yang dulu akan gagal karena S1-LINK sekarang OK di PC acuan.
  - [x] S3: penulisan file yang aman (`hostwrite.py`), mesin transaksi (`txn.py`), serta perintah `history` dan `rollback` (`txncmd.py`). Termasuk R7-T-08, R7-T-09, R7-T-12 dan teks retensi R7-H-02 dari bagian 19.6 rancangan. Digabung 23 Desember 2026 dan lulus tes sintetis. Tesnya memutus proses di setiap titik (saat menerapkan, memulihkan, dan membatalkan) dan memeriksa bahwa host tiruan kembali ke keadaan awal. Verifikasi independen dan pemeriksaan ulangnya tidak menemukan blocker atau major: ke-13 temuan putaran pertama tertutup; tujuh catatan kecil putaran kedua (4 minor, 3 nit) dan satu temuan tambahan sudah diperbaiki, masing-masing dengan tes yang gagal tanpa perbaikannya. Belum pernah dijalankan sebagai root di host asli.
  - [x] S6: mesin hook libvirt (`qemuhook.py`): menolak VM yang memakai penyimpanan, keyboard, atau kartu grafis milik host, dan menyiapkan huge page sebelum VM menyala lalu mengembalikannya sesudah VM mati. Digabung 23 Desember 2026 dan lulus tes sintetis, setelah dua putaran verifikasi independen dan penyesuaian dengan libvirt dan kernel Fedora 45 yang asli ([bagian 19.10 rancangan](rancangan/FASE4-BLUEVM-HOST.md)). Hook ini belum terpasang di host mana pun; pemasangannya di S7. Satu balapan kecil masih terbuka: S6-HANDOVER.
  - [ ] S5: `setup-vfio`/`remove-vfio` (keputusan D-01). Termasuk minor R7-H-01, R7-H-02, R7-H-03, R7-T-01, R7-T-02 dan nit S5 dari bagian 19.6 rancangan.
  - [ ] S7: `install-hooks`/`remove-hooks`. Termasuk R7-H-03, R7-T-11 dan R7-T-13 dari bagian 19.6 rancangan.
  - [x] S8: `hugepages status|alloc|free` (`hugepagecmd.py`) serta dua cek baru di `bluevm-host check`: mount hugetlbfs dan cukup tidaknya RAM untuk huge page VM blueVM. Digabung 23 Desember 2026 dan lulus tes sintetis. Verifikasi independen tidak menemukan blocker atau major; satu minor (Ctrl-C tidak mengakhiri penantian kunci) dan enam nit sudah diperbaiki. Belum pernah dijalankan sebagai root di host asli.
  - [ ] S4: `setup-iommu` (tidak menambah apa pun di AMD; tidak pernah `amd_iommu=on`).
  - [ ] S9: klien pkexec untuk GUI dan tes kebijakan polkit.
  - [ ] S12: tes alur ujung ke ujung dengan host tiruan.
  - [ ] S11: panduan pengguna `docs/BLUEVM-HOST.md` dan pembaruan ARSITEKTUR. Termasuk peringatan R7-H-03: jangan melepas GPU secara manual dengan `virsh nodedev-detach` saat host berjalan.
  - [ ] S10 (opsional): dialog **Fix...** di GUI.
  - [ ] S13 (setelah uji hardware): tes ulang dari rekaman keluaran alat asli di Fedora.
- [~] Program `bluevm-host` dengan perintah `check`, `setup-iommu`, `hugepages alloc|free`, dan `install-hooks`. Sudah ada: `check` (S1, S2), `history` dan `rollback` (S3), serta `hugepages` (S8). Perintah lain menyusul di S4, S5, dan S7.
- [~] Aturan polkit di `data/bluevm/` untuk pkexec. Kebijakan dengan 9 aksi sudah ada (S1); klien pkexec dan tes kesamaan aksi menyusul di S9.
- [ ] Hook libvirt `qemu.d/bluevm`: alokasi hugepages saat `prepare begin` dan pelepasan saat `release end`, hanya untuk VM bertanda blueVM, tanpa memanggil API libvirt.

## Fase 5: Integrasi Looking Glass

- [x] Rancangan rinci selesai 23 Desember 2026: [docs/rancangan/FASE5-LOOKING-GLASS.md](rancangan/FASE5-LOOKING-GLASS.md) versi 3.1, dengan fakta platform di [FASE5-FAKTA-PLATFORM.md](rancangan/FASE5-FAKTA-PLATFORM.md). Empat review dan satu pemeriksaan ulang; tidak ada temuan terbuka. Client B7 dan B8-rc1 dibangun dan dijalankan di container Fedora 45 (428 percobaan terekam), tanpa Windows dan tanpa kartu grafis sungguhan. **Belum ada kodenya**, dan belum ada yang dicoba di PC acuan. Bagian kodenya ([urutan dan ketergantungan](rancangan/FASE5-LOOKING-GLASS.md#12-slices)):
  - [ ] L0: pemilik membangun client Looking Glass B7 di Fedora dengan panduan (tanpa kode blueVM). Di container sudah berhasil dalam 47 detik.
  - [ ] L1: fakta tentang berkas shared memory (`lgshm.py`).
  - [ ] L2a dan L2b: menemukan, menjalankan, dan mengawasi client, dengan pesan untuk setiap kegagalan (`lookingglass.py`).
  - [ ] L3: perintah `bluevm-host setup-looking-glass`, sesudah S9 dan S12.
  - [ ] L4: pemeriksaan sebelum Start dan isi tab Setup.
  - [ ] L5: tombol dan menu **Open VM Screen**.
  - [ ] L6: membuka layar VM otomatis, dengan sakelar per VM.
  - [ ] L8: panduan pengguna `PANDUAN-LOOKING-GLASS.md` dan pembaruan dokumen.
  - [ ] L9: hasil dari PC acuan dengan Windows sungguhan.
- [ ] Deteksi Looking Glass client dan versinya (L2a).
- [ ] Tombol **Buka layar VM** dan opsi membukanya otomatis (L5, L6).
- [~] Ukuran shared memory dihitung otomatis dari resolusi. Rumusnya ada di `profile.py`, dan wizard sudah memakainya untuk resolusi yang dipilih; berkas aslinya baru dibandingkan di L1 dan L4.
- [-] Modul kernel KVMFR (`/dev/kvmfr0`): tidak masuk versi pertama (keputusan O-L3, menunggu hasil pengukuran di PC acuan).
- [ ] Panduan pemasangan Looking Glass host di Windows (L8).

## Fase 6: Switch GPU dinamis host ↔ VM

- [ ] GPU NVIDIA kembali ke driver `nvidia` saat VM mati, dan pindah ke `vfio-pci` saat VM start.
- [ ] Periksa proses yang membuka `/dev/nvidia*` sebelum VM start.
- [ ] Pastikan compositor desktop tidak membuka GPU NVIDIA.

## Profil Desktop Hardware (bagian Fase 3)

**[ ] Belum diimplementasikan.** Rancangan revisi menggantikan fase sampingan yang sebelumnya dibatasi. Kontrak model profil, audit perangkat, provisioning, dan validasi kini bagian Fase 3 serta [arsitektur](ARSITEKTUR.md#profil-desktop-hardware-kontrak-implementasi); validasi aplikasi dan performa menjadi gerbang Fase 7. [Spesifikasi teknis](TEKNIK-DESKTOP.md) menambahkan audit CPUID/timing/firmware/perangkat dan protokol uji Valorant/Vanguard per build; **belum ada hasil hardware atau game yang lulus**.

- [ ] Audit profil dan perangkat akhir, termasuk firmware, topology, storage, GPU multifunction, USB/input, display, dan audio, dengan golden XML dan migrasi berversi.
- [ ] Wizard menuntun pemasangan Windows, driver resmi, validasi keamanan, finalisasi perangkat, dan pengujian fungsi, serta dapat dilanjutkan sesudah reboot.
- [ ] Uji Windows 11 dengan Secure Boot, TPM 2.0, VBS/HVCI, Windows Update, dan driver NVIDIA aktif pada hardware acuan.
- [ ] Ukur CPU/GPU/frame time/latensi terhadap Windows native dan dokumentasikan hasil positif maupun negatif pada setiap skenario yang diuji.

- [ ] T0 inventory/audit provider dan laporan CPUID/timer/firmware/perangkat sebelum tuning; lihat [TEKNIK-DESKTOP.md](TEKNIK-DESKTOP.md#11-urutan-implementasi-dan-deliverable).
- [ ] Hardware profile v2, fingerprint host, audit perangkat serta opsi dedicated storage/USB berdasarkan gap, versioning, dan golden install/final XML.
- [ ] Protokol penerimaan Valorant/Vanguard per versi pada hardware+akun pengguna. Tidak boleh ditandai lolos dari validasi XML/game launch saja.

## Fase 7: Profil, rebranding, dan rilis beta

- [ ] Profil siap pakai: Desktop Hardware, AI/CUDA, dan Seimbang. Pembagian memori "Seimbang" sudah ada di perencana. Implementasi Desktop Hardware mengikuti rancangan terpadu Fase 3.
- [ ] Rebranding penuh: nama aplikasi, ikon, app ID, dan nama paket.
- [ ] Paket RPM untuk Fedora, lalu DEB atau Flatpak.
- [ ] Dokumentasi pengguna dalam bahasa Indonesia dan Inggris.

## Bug dan temuan review

Item yang dicentang sudah diperbaiki dan diverifikasi ulang pada 20 Desember 2026. Item itu tetap dicatat di sini sebagai riwayat.

- [x] `hostfs.py`: pengaman "jangan baca host asli saat tes" masih bisa terlewati lewat root `//` atau symlink ke `/`. Diperbaiki: root dibandingkan dengan `os.path.realpath`, dan pengaman juga aktif selama pytest berjalan (`PYTEST_CURRENT_TEST`).
- [x] `cpulist.py`: masih menerima teks aneh seperti `1_0`, `+3`, atau digit non-ASCII. Diperbaiki: hanya digit ASCII yang diterima.
- [x] `hostfs.py` (kecil): path dengan `..` bisa keluar dari folder palsu. Diperbaiki: path yang keluar dari root ditolak dengan `ValueError`.
- [ ] Bug upstream virt-manager, sudah ada sebelum blueVM dan bisa direproduksi tanpa blueVM: menghapus koneksi yang sedang aktif memicu `TypeError` di `vmmManager.conn_state_changed` (`virtManager/manager.py`). Sesuai aturan ARSITEKTUR, perbaikannya sebaiknya dikirim ke upstream.
- [ ] Bug upstream dengan pola yang sama seperti HC-UI-2. `close()` di `virtManager/host.py` dan `virtManager/manager.py`, serta `_close()` di `virtManager/vmwindow.py`, mengembalikan `None` kalau jendela sudah tersembunyi, sehingga GTK menghancurkan jendela pada permintaan tutup kedua. Di jalur jendela yang masih terlihat, ketiganya mengembalikan `1`.
  - Sudah direproduksi oleh reviewer di xvfb pada jendela Connection Details (`vmmHost`) upstream tanpa kode blueVM. Setelah dua pesan tutup dari window manager, jendela hancur, dan saat dibuka lagi isinya kosong. Saat aplikasi keluar muncul `AttributeError` di `hoststorage.py` dan `hostnets.py`.
  - Sesuai aturan ARSITEKTUR, perbaikannya dikirim ke upstream.

Temuan review ulang setelah perbaikan (20 Desember 2026). Perbaikan selesai 20 Desember 2026, diverifikasi oleh verifier terpisah, lalu dijalankan ulang oleh koordinator pada 21 Desember 2026:

- [x] UI-COLLECT (besar) `tests/test_bluevm_ui.py`: tanpa GTK 3, file ini gagal diimpor dan pytest berhenti saat koleksi, sehingga **tidak ada satu tes pun** yang berjalan. Ini akan terjadi di CI upstream, yang tidak memasang GTK. Diperbaiki: blok `# blueVM:` di `tests/conftest.py` tidak mengoleksi file ini kalau GTK 3 tidak ada, dan ringkasan pytest menyebut alasannya. Tes lain tetap jalan (317 lolos tanpa GTK).
- [x] PROF-FMT (minor, keamanan data) `profile.py`: image disk di luar storage pool hanya dikenali sebagai qcow2 atau raw. Image VirtualBox (VDI) atau VMware (VMDK) dipasang sebagai raw, dan image yang tidak bisa dibaca dipasang tanpa format. Windows Setup di VM bisa menimpa image aslinya. Diperbaiki: header image lokal di luar pool dibaca. qcow2 dan raw dipasang dengan format yang benar. qcow v1, QED, VMDK, VDI, VHD, VHDX, Parallels, Bochs, cloop, UML COW, dan LUKS ditolak dengan saran `qemu-img convert -O qcow2`. ISO dan image yang tidak bisa dibaca juga ditolak dengan pesan sendiri. Celah lanjutannya, P1–P4 di bawah, selesai di ronde 2.
- [x] PROF-RBD (nit) `profile.py`: volume pool jaringan (misalnya rbd `pool/volume`) ditolak di koneksi lokal. Diperbaiki: URL dicari dulu sebagai volume pool, dan format volume pool jaringan diambil dari libvirt.
- [x] HOSTFS-SYMLINK (nit) `hostfs.py`: pemeriksaan "path tidak boleh keluar dari folder palsu" hanya melihat teks path, belum mengikuti symlink. Ini hanya berpengaruh ke tes; root asli `/` tidak terdampak. Sebagian diperbaiki: path di-resolve dengan `os.path.realpath` dan dibandingkan dengan root yang di-resolve sekali saat `HostFS` dibuat (6 tes baru). Tersisa H1 dan H3 di bawah. Selesai di ronde 2: `HostFS` kini memakai pembaca symlink sendiri yang berjalan per komponen dan tidak bergantung pada versi Python. Uji acak verifier pada 1000 susunan folder, dibandingkan dengan kernel, tidak menemukan satu pun jalan keluar dari root.
- [x] UI-WIRING (nit) `tests/test_bluevm_ui.py`: tiga perbaikan UI (deskripsi pembaca layar, ringkasan status, menu Quit) belum dijaga tes. Membatalkan salah satunya tidak membuat tes gagal. Diperbaiki: 4 tes baru dan 2 tes yang ditulis ulang dengan widget pengganti. Ketiga mutasi asli dan 34 variannya tertangkap.

Temuan verifier perbaikan (21 Desember 2026). Diperbaiki di ronde 2, lalu diverifikasi verifier terpisah:

- [x] P1 (minor, keamanan data) `profile.py`: volume di dalam storage pool tidak dicek header-nya. libvirt melaporkan VHDX, deskriptor VMDK, dan volume LUKS sebagai raw, sehingga volume itu bisa dipasang sebagai raw. Diperbaiki: volume file lokal yang dilaporkan raw atau tanpa format dicek header-nya kalau bisa dibaca; volume terenkripsi ditolak untuk semua peran; volume yang tidak bisa dibaca (misalnya milik root) tetap memakai format dari libvirt.
- [x] P2 (nit) `tests/test_bluevm_profile.py`: 5 mutan pembaca header lolos dari tes, misalnya format `unknown` dari libvirt, awal deskriptor VMDK, dan baris CRLF.
- [x] P3/P4 (nit) `profile.py`: arsip atau image terkompresi (tar, zip, gzip, xz, bzip2, zstd, 7z) dan VHD *fixed* di luar pool dipasang sebagai raw. Folder yang dipilih sebagai ISO menghasilkan CD-ROM `type='dir'`, yang ditolak libvirt saat VM dinyalakan. Diperbaiki: arsip ditolak dengan saran mengekstrak dulu, VHD yang footer-nya hanya di akhir file ditolak, dan folder ditolak sebagai ISO.
- [x] U1/U2 (nit) `tests/test_bluevm_ui.py`: widget pengganti menerima API GTK apa pun, termasuk yang tidak ada di GTK asli. `_checks_done_cb`, `_set_status`, `_set_busy`, dan `_clear_results` yang asli belum dites. 4 dari 5 mutasi HC-UI-8 belum tertangkap: hasil worker lama ikut tampil, pemeriksaan ulang yang antre hilang, menu blueVM dipasang setelah Help, dan `show()` tidak menaikkan penghitung jendela. Diperbaiki: widget pengganti dicek terhadap kelas GTK asli, metode asli halaman dan jendela ikut dijalankan, dan 88 dari 88 mutasi tertangkap.
- [x] H1–H5 (nit) `hostfs.py`: di Python < 3.13, `os.path.realpath` berhenti di symlink loop, sehingga loop + `..` + link ke luar masih bisa keluar dari root palsu (H1). Docstring "tidak ada yang dibaca di luar root" tidak tepat, karena `realpath` memeriksa path di luar root (H2). Tes `test_bluevm_hostfs_host_root_unresolved` mematikan pengaman (H3). Belum ada tes bahwa root hanya di-resolve sekali (H4). Byte NUL di path membuat `exists`/`isdir` melempar `ValueError` di root palsu, padahal di root asli hasilnya `False` (H5). Hasil ronde 2: H2, H3, dan H4 diperbaiki. H1 dan H5 sebagian: celahnya tertutup, tapi beberapa mutan belum tertangkap tes dan root palsu masih di-resolve dengan `realpath`. Selesai di ronde 3 (R3-H).

Temuan verifier ronde 2 (21 Desember 2026), diperbaiki di ronde 3 dan dinyatakan beres oleh verifier terpisah:

- [x] R3-P (profil). Keputusan koordinator demi keamanan data: volume pool yang dilaporkan libvirt sebagai raw tapi header-nya qcow2 **ditolak** dengan saran me-refresh pool, bukan dipasang sebagai qcow2. Header yang mungkin ditulis guest tidak boleh menentukan format atau rantai *backing file*. Juga: image qcow2 dengan *backing file* ditolak (blueVM hanya memakai image mandiri), qcow2 terenkripsi (`crypt_method`) ditolak, pesan VHD rusak dibedakan dari VHD *fixed*, dan 6 mutan yang masih lolos dikunci dengan tes.
- [x] R3-U (tes UI). Minor: status widget pengganti disimpan di atribut publik yang tidak dimiliki widget asli, sehingga kode yang salah tetap lolos tes. Juga: tipe argumen dan `None`, `show_all()` beserta flag `visible` dari `.ui`, nilai kembalian `_checks_done_cb`, `run_checks()` di koneksi yang terputus, serta `_cleanup()` dan `show_instance()` jendela.
- [x] R3-H (`hostfs.py`). Minor: root yang diganti menjadi symlink setelah `HostFS` dibuat bisa memindahkan pembacaan keluar root; batas lompatan symlink untuk link absolut belum dikunci tes. Juga: mutan resolver yang tersisa, byte NUL dan karakter surrogate yang perilakunya belum seragam, dan root palsu yang masih di-resolve dengan `realpath`.

Hasil ronde 3: profil sekarang juga menolak qcow2 dengan *external data file*; root `HostFS` di-resolve sendiri seperti kernel (tanpa `realpath`) dan dikunci per (st_dev, st_ino) pada pembacaan pertama; tes UI bertambah dari 20 menjadi 26 dan widget pengganti dicek terhadap API PyGObject asli. Tidak ada kode produk UI yang berubah, karena tidak ditemukan bug produk.

Temuan verifier ronde 3 (21 Desember 2026). Dikerjakan di ronde 4 bersama gelombang implementasi pertama:

- [x] R4-P (profil). Minor: penolakan `<backingStore>` sejak ronde 3 ikut menolak volume snapshot LVM, yang sebelumnya diterima, dengan saran yang tidak bisa dipakai di pool logical. Minor: volume file yang dilaporkan libvirt sebagai qcow2 tidak dibaca, sehingga *external data file* di dalamnya tidak terdeteksi, dan header qcow2 tulisan guest kembali dipercaya setelah libvirt memindai ulang pool. Nit: nama pool dalam perintah `virsh pool-refresh` belum di-quote untuk shell, saran refresh untuk versi qcow2 yang tidak dikenali libvirt, dan data uji yang belum membedakan field yang bersebelahan. Sisa temuan R4-P ditutup di W0 (gelombang 2a):
  - Volume qcow2 lokal yang dapat dibaca harus berheader qcow2 QEMU versi 2 atau 3.
  - Versi qcow2 lain ditolak juga di luar pool untuk semua peran (versi 1 adalah QCOW v1: ditolak sebagai disk VM, dipakai sebagai raw untuk ISO).
  - Header yang terlalu pendek untuk field versi dihitung versi 0.
  - Saran refresh menjadi `virsh -c <URI> pool-refresh --pool=<nama>` yang di-quote untuk shell, di akhir pesan.
  - Header `QFI` yang tetap dianggap qcow2 oleh probe libvirt ditolak tanpa saran refresh.

  Status: diimplementasikan dan lulus tes sintetis. Perintah `virsh` belum dijalankan karena `virsh` tidak ada di WSL, dan perilaku libvirt/QEMU nyata belum diverifikasi.
- [x] R4-U (tes UI, 4 nit, dikerjakan di W3). Flag `visible` item submenu belum dicek, urutan dua pengecekan di `_checks_done_cb` belum dikunci tes, widget pengganti menolak `inf`/`NaN` untuk gfloat padahal PyGObject menerimanya, serta tooltip ikon status dan pembungkusan teks di baris hasil belum dicek.
- [x] R4-H (`hostfs.py`, 7 nit). Separuh `st_dev` dari kunci root dan penolakan symlink pada root yang sudah dikunci belum dikunci tes; beberapa kasus tepi kesamaan dengan kernel dan pengodean nama belum dikunci tes; byte NUL atau surrogate di teks root diterima sebagai root yang belum ada; socket uji bisa gagal di path sementara yang panjang; dan dua catatan docstring (celah folder induk dan inode yang dipakai ulang).

Temuan gelombang 2a, S1, dan gerbang koordinator (21 Desember 2026):

- [x] Verifier W0, W1, dan W3: 2 major dan 6 minor W1, 1 minor dan 4 nit W0, serta 3 minor dan 5 nit W3 diperbaiki. Verifier ulang menyatakan 30 dari 30 butir terpenuhi.
- [x] Verifier S1 (keamanan, serta kemampuan uji dan konvensi): tidak ada blocker atau major. Semua temuan minor dan nit (S1-SEC-01 sampai S1-SEC-14, F1 sampai F11) ditangani dalam satu ronde. Contohnya: exit code tetap benar saat pembaca output tertutup, pengaman tes menolak tanpa pernah memanggil fungsi asli, dan root palsu harus absolut dan kanonis. F12 dicatat sebagai penyimpangan yang disengaja: `_cpu_vendor()` tetap memakai vendor dari capabilities libvirt bila `/proc/cpuinfo` tidak terbaca. Sesuai kebijakan kecepatan, verifikasi ulang kedua tidak dijalankan karena tidak ada blocker atau major; gantinya gerbang koordinator.
- [x] HERM-1-LOG (minor, isolasi tes; ditemukan gerbang koordinator). Pada sesi pytest yang ikut mengoleksi `tests/test_urls.py`, modul upstream itu menghapus `VIRTINST_TEST_SUITE` saat diimpor. Tes `bluevm-host` yang berjalan sebagai user biasa lalu menulis log virt-install ke home asli (`~/.cache/virt-manager/bluevm-host.log` di WSL; isinya hanya data host palsu dan test driver, tanpa pembacaan host), dan 3 tes logging S1 gagal. Run pytest biasa tidak terdampak karena `test_urls.py` tidak dikoleksi. Diperbaiki 21 Desember 2026: `isolated(tmp_path)`, isi fixture `bluevm_isolation` di `tests/bluevm_fakes.py`, kini memasang `VIRTINST_TEST_SUITE=1` dan `XDG_CACHE_HOME` per tes (`<tmp_path>-xdg-cache`, yang baru dibuat kalau ada kode yang menulis ke sana) lewat MonkeyPatch yang sama dengan patch lainnya, lalu mengembalikan keduanya saat blok selesai. 4 tes baru di `tests/test_bluevm_fakes.py` mengunci nilai, pemulihan, skenario `test_urls.py`, dan log yang sengaja ditulis ke direktori cache tes. Tidak ada kode produk yang diubah. Agen perbaikan menangkap 13 dari 13 mutan. Verifier terpisah tidak menemukan blocker atau major: 16 dari 17 mutannya tertangkap (1 sisa ekuivalen dalam pemakaian fixture), dan home sementara tetap kosong di sesi HERM-1. Docstring yang menyebut semua tes blueVM berjalan di dalam fixture (F2) dikoreksi koordinator; F1, F3, dan F5 dicatat di sisa terbuka S1 di bawah. Log dan folder `/root/.cache/virt-manager` yang dibuat gerbang pertama di WSL sudah dihapus koordinator.
- [x] RV-1 dan RV-2 (nit, tes W3): penolakan *internal child* di widget pengganti dan pembungkus fungsi worker yang bersarang dikunci tes, 22 Desember 2026.
- [x] RV-3 (nit, tes W1): error libvirt saat `discard_vm` membaca record tersimpan dikunci tes (`test_bluevm_provisioning_discard_record_unreadable`), 22 Desember 2026. Error diteruskan sebelum undefine, dengan dan tanpa record. Mutan untuk RV-1 sampai RV-3, F1, F3, F5, dan teks vfio: 15 dari 15 tertangkap di salinan scratch.
- [x] RV-4 (nit, rancangan W1): kalau semua jawaban setelah `windows-installed`, lalu `windows-installed` sendiri, dicabut berurutan, Start Over muncul lagi dan konfirmasinya menyatakan Windows belum terpasang. Diputuskan 22 Desember 2026: Start Over tetap muncul supaya centang yang keliru bisa dibatalkan, tapi konfirmasinya tidak pernah lagi menyatakan Windows belum terpasang. Teksnya mengatakan langkah setup tidak menunjukkan Windows terpasang, dan apa yang hilang bila ternyata sudah (lihat SAF-07 di [rancangan wizard](rancangan/FASE3-WIZARD.md#13-review-disposition)).
- [x] RPM-1 (major, paket; ditemukan run GitHub pertama, 22 Desember 2026). RPM `virt-manager-common` tidak bisa dipasang: "nothing provides /usr/sbin/python3". Kalau `PATH` mendahulukan `/usr/sbin`, seperti pada root dan pembuatan RPM di container, meson menemukan `/usr/sbin/python3`, dan alamat itu tertulis di baris pertama `bluevm-host`. Akibatnya langkah tes di GitHub tidak pernah sempat berjalan. Diperbaiki di `data/bluevm/meson.build`: `/usr/bin/python3` dipakai kalau berkasnya sama. Dibuktikan dengan tiga susunan `PATH` (termasuk lingkungan virtual Python) dan dikunci di `test_bluevm_registration_data_meson`; tes instalasi meson menyusul di S9.
- [x] RPM-2 (major, paket; ditemukan saat memeriksa checklist hardware, 22 Desember 2026). Paket blueVM bernama sama dengan paket virt-manager dari Fedora, tetapi versinya lebih rendah (5.1.0-1 lawan 5.1.0-5). Paketnya bisa dipasang, tetapi `dnf upgrade` berikutnya menggantinya dengan paket Fedora dan `bluevm-host` hilang. Diperbaiki dengan `Epoch: 1` di `virt-manager.spec.in`. Dibuktikan dengan dnf sungguhan di container Fedora 45 (belum di PC asli): tanpa epoch blueVM tergusur; dengan epoch ia terpasang di atas paket Fedora, bertahan setelah `dnf upgrade` seluruh sistem, dan `dnf distro-sync virt-manager virt-manager-common` mengembalikan paket Fedora. Dikunci di `test_bluevm_registration_spec_epoch` (4 dari 4 mutan tertangkap). Akibat yang perlu diingat: naik ke rilis Fedora berikutnya biasanya memakai cara distro-sync, jadi sesudahnya blueVM harus dipasang ulang. Satu hal lagi yang dibuktikan di container: bangunan baru blueVM bernomor sama dengan bangunan lama, jadi `dnf install` menjawab "Nothing to do" dan berkas lama tetap terpakai; bangunan baru harus dipasang dengan `dnf reinstall`.
- [x] RV-5 (nit, dokumen): catatan dokumen format disk menyebut qcow2 "versi selain 2 atau 3" ditolak dengan pesan versi, padahal versi 1 dikenali sebagai QCOW v1. Dikoreksi koordinator sebelum teksnya masuk ARSITEKTUR.
- [x] Sisa S1 yang ditutup 22 Desember 2026 di Fedora:
  - F3 (minor): fixture isolasi dipasang di keenam modul yang belum memakainya (detect, plan, profile, provisioning, ui, gtkguard), dan `test_bluevm_registration_isolation_fixture` mewajibkannya untuk setiap modul `tests/test_bluevm_*.py`;
  - F1 (nit): `isolated()` bersarang yang badannya melempar exception terbukti memulihkan kedua variabel;
  - F5 (nit): `fake_root()` menolak root di atas `tmp_path` tes;
  - aturan POTFILES: bagian 6.7 rancangan wizard dan bagian 12.3 rancangan Fase 4 diselaraskan. File `ui/bluevm-*.ui` hanya wajib terdaftar bila memuat teks terjemahan.
  - Gerbang sesudahnya: seluruh pytest 1807 lolos, 0 gagal, 3 dilewati; 1194 tes blueVM lolos di backend libxml2 dan etree; sesi HERM-1 dengan `HOME` sementara menulis 0 file ke home; lint bersih.
- [ ] Sisa terbuka S1:
  - kebijakan polkit memuat 9 aksi, sedangkan `SUBCOMMANDS` baru berisi `check`; S9 menambah tes kesamaan.
- [x] Peringatan SEC-17 ("Running as root from ...") muncul dua kali di stderr pada run `--debug` teks (kosmetik). Diperbaiki 22 Desember 2026: dengan `--debug` hanya baris log yang tampil. Tesnya mencakup keempat gabungan `--debug` dan `--json`, dan terbukti gagal pada perilaku lama.

Temuan minor dari review adversarial (kode ID dipakai di catatan review):

- [x] HC-2 `hostcheck.py`: kalau libvirt tidak memberi data PCI, atau datanya tanpa kelas PCI, Host Check melaporkan GPU hilang dan menyarankan memasang ulang kartu. Diperbaiki: hasilnya peringatan dengan saran memasang driver node device libvirt, atau memakai libvirt 5.2 ke atas untuk kelas PCI.
- [x] HC-3 `hostcheck.py`: kalau QEMU untuk x86_64 belum terpasang, saran yang muncul malah mengaktifkan VT-x/AMD-V di BIOS. Diperbaiki: sarannya memasang QEMU lalu me-restart libvirt.
- [x] HC-4 `detect.py`: aturan IOMMU group lebih ketat dari aturan kernel VFIO. Perangkat tanpa driver di group yang sama, misalnya "PCIe Dummy Host Bridge" di platform AMD, membuat GPU dilaporkan ERROR padahal VM tetap bisa jalan. Ini relevan untuk hardware acuan. Diperbaiki mengikuti aturan kernel VFIO, dan penyimpangan dari ROADMAP Fase 2 dicatat di [ARSITEKTUR](ARSITEKTUR.md#penyimpangan-dari-roadmap).
- [x] TP-1 `plan.py`: strategi L3 ikut aktif di APU Zen 2 dengan satu CCD (satu L3 per CCX), sehingga VM tidak bisa diberi lebih banyak core. Ryzen 5 5500GT (Zen 3, satu L3) tidak terdampak. Diperbaiki: AMD family 17h tidak lagi dipisah per L3.
- [x] PROF-1 `profile.py`: pembuat XML membuat storage pool permanen yang autostart di host, bahkan kalau pembuatan XML akhirnya gagal. Diperbaiki: pembuat XML tidak membuat, menyalakan, atau me-refresh storage pool.
- [x] PROF-3 `profile.py`: grafis SPICE dan channel `spicevmc` tetap ditulis walaupun domcaps menyatakan QEMU tidak mendukung SPICE. Diperbaiki: XML tidak dibuat dan muncul pesan error. Host Check juga punya pemeriksaan SPICE.
- [x] HC-UI-1 `virtManager/bluevm/hostcheck.py`: ringkasan menampilkan "No problems found." dengan ikon OK padahal pemeriksaan tidak dijalankan. Diperbaiki: ringkasan menyebut jumlah pemeriksaan yang tidak bisa diselesaikan, dengan ikon info.
- [x] HC-UI-2 `virtManager/bluevm/window.py`: permintaan tutup kedua pada jendela yang sudah tersembunyi menghancurkan jendela, sehingga membukanya lagi menampilkan jendela kosong. Diperbaiki: jendela hanya disembunyikan, juga lewat tombol X.
- [x] HERM-1 tes: pengaman `HostFS` mati kalau `tests/test_urls.py` atau `tests/test_inject.py` dari upstream ikut dijalankan dalam satu sesi pytest, karena keduanya menghapus variabel `VIRTINST_TEST_SUITE`. `test_local_host_policy` lalu membaca host asli. Diperbaiki: tes memasang pengganti `HostFS` sebelum pemanggilan pertama, dan pengaman juga aktif lewat `PYTEST_CURRENT_TEST`.
- [x] CB-2 `README.md`: status masih menyebut kode identik dengan upstream, dan tabel dokumen belum memuat PROGRESS.md. Diperbaiki 20 Desember 2026: status dan tabel dokumen diperbarui.
- [x] CB-1 `PROGRESS.md`: item codespell di [Butuh keputusan pemilik](#butuh-keputusan-pemilik) salah. Sudah dikoreksi.

29 temuan nit lainnya, dikelompokkan per bagian:

- [x] Host Check: teks dan saran yang kurang tepat, kalimat jamak tanpa `ngettext`, serta fungsi yang gagal kalau diberi `vmmConnection` alih-alih koneksi virtinst (HC-1, HC-5 sampai HC-8, CB-4). Diperbaiki.
- [x] Perencana: pembulatan yang bertentangan dengan ambang peringatan, pesan "0 core", model CPU offline yang tidak seperti libvirt asli, dan CPU hybrid tanpa SMT (TP-2 sampai TP-5). Diperbaiki beserta CB-3: setiap baris `plan.py` dan `topology.py` tersentuh tes.
- [x] XML profil: pesan error, belum ada cek minimum Windows 11, disk virtio tanpa ISO virtio-win, penanda profil, tidak ada perangkat suara untuk audio Looking Glass, dan tes yang hanya berjalan di satu backend XML (PROF-2, PROF-4 sampai PROF-9). Diperbaiki.
- [x] UI: teks dialog, aksesibilitas, nama file `ui/bluevm.ui` yang tidak sesuai pola `ui/bluevm-*.ui`, dan belum ada tes UI di repo (HC-UI-3 sampai HC-UI-8). Diperbaiki: file jendela sekarang `ui/bluevm-window.ui`, jendela punya menu File, dan `tests/test_bluevm_ui.py` menguji logika UI tanpa widget sungguhan.
- [x] Tes dan konvensi: kebijakan host lokal untuk URI default, dua implementasi kebijakan host lokal yang berbeda, satu jalur kode tanpa tes, dan tabel lokasi file di ARSITEKTUR (HERM-2, HERM-3, CB-3, CB-6). Diperbaiki: Host Check dan perencana CPU memakai satu kebijakan (`hostfs.local_hostfs()`), yang juga mengenali test driver lewat URI default.
- [x] CB-5 `PROGRESS.md`: kalimat bahwa hardware PC tidak dibaca sama sekali bertentangan dengan pemeriksaan read-only. Sudah dikoreksi.
- [ ] CB-7: perubahan nama `README.md` upstream menjadi `README.virt-manager.md` akan konflik setiap kali README upstream berubah. Ini butuh keputusan pemilik (lihat di bawah).

Temuan pemeriksaan W2 (22 Desember 2026):

- [x] DISCARD-USERS (major, keamanan data, `provisioning.py`): Start Over dengan centang hapus disk bisa menghapus volume yang masih dipakai VM lain, kalau VM itu menulis alamat file yang sama dengan cara lain, misalnya dengan `//` atau lewat symlink. Pemeriksaannya hanya membandingkan teks alamat. Dua agen mereproduksinya dengan test driver libvirt; fitur ini belum punya tombol di aplikasi, jadi belum ada pengguna yang terdampak. Diperbaiki 23 Desember 2026 dalam W1b: wizard dan Start Over memakai satu pencarian yang membandingkan berkasnya, bukan teks alamatnya, dan membaca ulang semua VM serta pool tepat sebelum menghapus.

Temuan uji alat Fedora 45 yang asli (22 Desember 2026):

- [x] S1-LINK (major, `hostrun.py`): di Fedora, `/usr/bin/restorecon` dan `/usr/bin/modprobe` adalah link ke `setfiles` dan `kmod`. `resolve_tool()` mengembalikan target link itu, lalu `Runner` menolaknya. Akibatnya setiap perintah pengubah host akan berhenti sebelum mengubah apa pun. Host tiruan di tes memakai file biasa, jadi masalah ini tidak terlihat. Diperbaiki 23 Desember 2026: target dan setiap folder yang dilewati link tetap diperiksa, tetapi alat dijalankan dengan namanya sendiri, dan host tiruan memakai link yang sama seperti Fedora.
- [x] S1-BUSY (minor, `hostrun.py`, `hostinspect.py`): timer Fedora menjalankan `dnf5 makecache` beberapa kali sehari, dan proses itu dianggap sedang mengubah paket, sehingga perintah blueVM ditolak atau dibatalkan. Proses di dalam container juga ikut terhitung. Diperbaiki 23 Desember 2026: hanya `dracut`, `kernel-install`, dan `grubby` di luar container yang dianggap sibuk; untuk dnf dan rpm, kunci rpm yang menentukan.
- [ ] S6-HANDOVER (minor, `qemuhook.py`; ditemukan penulis S8 di host tiruan): kalau VM kedua dinyalakan tepat saat VM pertama berhenti, VM kedua menghitung huge page bekas VM pertama sebagai miliknya. Pembersihan VM pertama lalu mengembalikan halaman itu, sehingga VM kedua gagal menyala; percobaan kedua berhasil. Tidak ada yang rusak. Perbaikan: halaman yang sudah dihitung diserahkan ke catatan VM kedua. S8 sudah digabung, jadi perbaikan ini berikutnya; pesan hook tentang RAM yang kurang ikut disesuaikan, karena masih menyarankan `--profile default` untuk VM berukuran apa pun.
- [x] CHECK-SUMMARY (nit, `hostcheck.py`): kalimat penutup "No problems found, but 1 check could not be completed." tidak menyebut pemeriksaan mana. Ditemukan saat `check` dijalankan di PC acuan, 23 Desember 2026. Diperbaiki hari itu juga: kalimatnya sekarang menyebut nama pemeriksaannya, di `bluevm-host check`, jendela Host Check, dan halaman pertama wizard.
- [ ] VFIO-IDS (major, rancangan S5; ditemukan pemeriksa kedua fakta platform): modul `vfio-pci` hanya memakai baris `ids=` terakhir. Berkas lama di `modprobe.d`, misalnya `vfio.conf` dari panduan di internet, bisa menggantikan ID dari blueVM. Kalau berkas itu menyebut perangkat yang dibutuhkan host, `setup-vfio` malah mengaktifkannya sejak boot. Di VM uji, vfio-pci mengambil disk sistem dan Fedora tidak bisa menyala lagi; parameter `module_blacklist=vfio_pci` memulihkannya. PC acuan tidak punya berkas atau parameter seperti itu. Perbaikan: `setup-vfio` menolak dan menyebut tempatnya selama ada ID lain untuk vfio-pci. Lihat [fakta F9.36](rancangan/FASE4-FAKTA-PLATFORM.md).

## Keterbatasan yang diketahui

- Di hardware nyata baru pemeriksaan read-only yang terverifikasi: Host Check di aplikasi dan `bluevm-host check` sebagai pengguna biasa. Semua yang mengubah host, VM Windows, dan passthrough belum pernah dijalankan di sana. Data uji lain sintetis, kecuali daftar perangkat PCI di `bluevm-b550.xml`.
- Test driver libvirt 12 membuang elemen `<driver>`, jadi pembacaan nama driver hanya diuji dengan string XML dan folder sysfs palsu.
- GPU diskrit AMD atau Intel ikut dihitung sebagai "iGPU", sesuai definisi di ROADMAP.
- Strategi CPU berbasis L3 memberi VM satu blok L3 saja. Ini konservatif untuk CPU dengan 4 CCD atau lebih.
- Topologi guest selalu 1 socket dan 1 die.
- XML hanya menulis `<hugepages/>`, jadi rencana hugepages 1 GB membutuhkan `default_hugepagesz=1G` di host.
- Fitur Hyper-V tambahan mengikuti default upstream, yang bergantung pada host (domcaps dan vendor CPU).
- Fungsi-fungsi GPU ditempatkan di root port PCIe guest yang terpisah, bukan dalam satu slot multifunction.
- Pemeriksaan firmware Secure Boot bergantung pada enum `secure` di domcaps. Belum dipastikan apakah itu berarti firmware secboot sudah terpasang di setiap versi libvirt.
- Kode GTK hanya dites tanpa widget sungguhan: `tests/test_bluevm_ui.py` menguji teks, handler, dan file `.ui` dengan objek pengganti. Perilaku widget asli baru diverifikasi lewat smoke test di xvfb di luar repo, karena dogtail dan pyatspi untuk `tests/uitests` tidak terpasang.
- `tests/test_bluevm_ui.py` butuh GTK 3. Tanpa GTK 3 file itu tidak dikoleksi dan ringkasan pytest menyebut alasannya, sehingga tes lain tetap jalan. Workflow CI upstream (`.github/workflows/ci.yml`, Fedora) tidak memasang GTK 3, jadi 15 tes UI tidak berjalan di sana (lihat [Butuh keputusan pemilik](#butuh-keputusan-pemilik)).
- `tests/test_checkprops.py` upstream tidak bisa lolos di WSL ini. 7 properti XML dan 7 opsi CLI upstream hanya dites oleh 2 tes `test_cli` yang dilewati karena libvirt 12.0.0 lebih lama dari 12.1.0 dan 12.7.0.
- Ikon status mengikuti tema GTK. Tema Adwaita baru tidak punya `emblem-default`, jadi dipakai ikon cadangan.
- Ukuran jendela blueVM belum disimpan antar sesi.

## Lingkungan pengembangan dan cara membatalkannya

Sejak 22 Desember 2026 pengembangan berjalan langsung di Fedora 45, sebagai pengguna biasa:

- Paket dari langkah 3.2 dan 3.7 [PINDAH-KE-FEDORA](PINDAH-KE-FEDORA.md#37-pasang-paket-pengembangan-butuh-sudo), dipasang pemilik. Untuk membatalkan: cari nomornya di `dnf history list`, lalu `sudo dnf history undo <id>`. Keadaan sebelumnya ada di `~/bluevm-sebelum-pasang.txt`: git, cpio, dan paket libvirt, QEMU, OVMF, dan swtpm sudah terpasang, sedangkan virt-manager dan python3-libvirt belum.
- black 25.1.0 dan ruff 0.12.0 di `~/.local/share/bluevm-lint`. Untuk membatalkan: hapus folder itu.
- Identitas git khusus repo ini. Untuk membatalkan: `git config --unset user.name` dan `git config --unset user.email`.
- Data perangkat mentah di `~/.local/share/bluevm-hostfacts`, di luar repo. Boleh dihapus.

Lingkungan WSL yang lama tidak dipakai lagi.

## Butuh keputusan pemilik

- [x] Buat repo `origin`: https://github.com/multi-moon-project/bluevm.
- [x] Commit dan push. Disetujui 21 Desember 2026: push ke `origin` kalau semua tes lolos. Artinya semua tes blueVM lolos, dan seluruh pytest hanya gagal pada 5 kegagalan lingkungan WSL yang sudah dikenal (sama dengan baseline upstream). Commit dibuat di branch `bluevm`, bukan di `main` upstream, supaya merge dari upstream tetap bersih. Sebelum push, isi repo dicek dulu supaya tidak ada data pribadi.
- [x] Nama dan email untuk commit: identitas noreply GitHub yang sama dengan commit pertama, dengan jam UTC. Dipastikan pemilik 22 Desember 2026.
- [x] Pemeriksaan otomatis GitHub. **Diputuskan pemilik 22 Desember 2026:** `virtinst/bluevm/artifacts.py` dikecualikan dari pemeriksaan gaya kode (satu baris `exclude` di `.pre-commit-config.yaml`; isinya tidak diubah), dan laporan cakupan tes boleh dikirim ke Codecov, jadi `ci.yml` tetap seperti upstream. Hasil pertama yang lengkap (commit `fac114b3e`): kedua workflow **lolos**. RPM dibuat dan dipasang, lalu 1751 tes lolos, 0 gagal, 3 dilewati, sebagai root di container Fedora. 56 tes UI tidak dikoleksi karena GTK 3 tidak ada di sana. Codecov menolak laporannya ("Token required"); itu tidak menggagalkan run, dan baru diterima kalau pemilik membuat akun dan token.
- [x] Petunjuk awal di `CLAUDE.md`. **Diputuskan pemilik 22 Desember 2026: dibiarkan.** File itu masih menyuruh setiap sesi mulai dari antrean T0–T5, yang tidak dikerjakan. Sesi pengembangan mengikuti PROGRESS dan [bagian 5 dokumen pindahan](PINDAH-KE-FEDORA.md#5-urutan-pekerjaan-di-fedora), bukan antrean itu.
- [x] Sumber paket `rpmfusion-nonfree-nvidia-driver` dimatikan pemilik, 22 Desember 2026, supaya driver NVIDIA tidak terpasang tanpa sengaja di host. Dipastikan dengan `dnf repolist`; tidak ada paket driver NVIDIA (`nvidia-gpu-firmware` adalah firmware bawaan Fedora untuk nouveau).
- [ ] Namespace metadata blueVM dan awalan aksi polkit, saat ini sementara: `urn:bluevm:libvirt:domain:1.0` (penanda VM), `urn:bluevm:libvirt:provisioning:1.0` (status provisioning wizard), dan `org.bluevm.host.*` (polkit). Pastikan sebelum rilis pertama, karena namespace tersimpan di XML setiap VM dan hook mengenali VM blueVM lewat namespace itu (O-1, O-W1).
- [x] Hostdev GPU `managed='no'` (O-W17, bersama Fase 4; bagian W0). **Disetujui pemilik 21 Desember 2026.** Sejak W0 profil memakai `managed='no'` untuk semua fungsi GPU: libvirt tidak melepas GPU dari driver Fedora (nouveau) saat VM menyala dan tidak mengembalikannya saat VM mati. Pada kartu Ampere seperti RTX 3070 Ti, pelepasan driver saat sistem berjalan dilaporkan bisa membekukan GNOME atau membuat kernel crash, dan libvirt tidak lagi melakukannya. GPU harus sudah diikat ke `vfio-pci` sejak boot (`bluevm-host setup-vfio`, D-01). Kalau belum, libvirt menolak menyalakan VM dengan pesan "Unmanaged PCI device ... must be manually detached from the host" (belum diverifikasi di hardware, H-10). VM yang dibuat sebelum W0 masih `managed='yes'` dan tidak diubah otomatis. Hanya untuk VM seperti itu, selama Host Check belum melaporkan hook terpasang, tab Setup memberi peringatan agar VM dinyalakan lewat tombol Start blueVM.
- [ ] Keputusan rancangan lainnya: [bagian 17 rancangan Fase 4](rancangan/FASE4-BLUEVM-HOST.md#17-decisions-only-the-owner-can-make) dan [bagian 11 rancangan wizard](rancangan/FASE3-WIZARD.md#11-owner-decisions). Implementasi memakai usulan default yang tertulis di sana sampai pemilik memutuskan lain. Usulan itu umumnya pilihan yang paling hati-hati: menolak kasus yang belum didukung, atau hanya menampilkan perintah tanpa menjalankannya.
- [ ] Pertahankan atau hapus paket WSL di atas setelah pekerjaan selesai.
- [ ] `virtinst/bluevm/artifacts.py`. Modul audit artifak T0 ini ditambahkan di luar jalur ini pada 20 Desember 2026, bersama `CLAUDE.md`, dan ikut terpasang lewat `virtinst/bluevm/meson.build`. Belum ada tes atau kode lain yang memakainya, dan file ini gagal ruff (9 baris lebih dari 100 karakter) dan black. Jalur ini tidak merawatnya, karena T0 tidak dikerjakan (lihat [Jadwal aktif T0–T5](#jadwal-aktif-t0t5)). Pilihannya: hapus file itu beserta barisnya di `meson.build`, atau pertahankan sebagai pekerjaan terpisah yang dirawat pemiliknya sendiri. **Keputusan sementara pemilik (21 Desember 2026): jangan dihapus dulu.** File itu tetap ada dan tetap tidak dirawat di jalur ini.
- [ ] CI untuk tes UI. `tests/test_bluevm_ui.py` butuh GTK 3, sedangkan job CI upstream hanya memasang RPM `virt-install` dan `virt-manager-common`. Tanpa GTK, file itu sekarang tidak dikoleksi (tidak lagi menghentikan pytest), tapi 56 tes UI-nya juga tidak berjalan (dipastikan di run GitHub 22 Desember 2026). Pilihannya: tambahkan pemasangan GTK 3 (misalnya RPM `virt-manager` hasil build) ke `.github/workflows/ci.yml` dengan komentar `# blueVM:`, atau jalankan tes UI hanya di lingkungan yang punya GTK.
- [ ] Tes UI dogtail untuk jendela blueVM. Tempatnya di `tests/uitests` milik upstream, yang belum ada di tabel lokasi file ARSITEKTUR. Lingkungan ujinya butuh dogtail, pyatspi, dan Atspi.
- [x] Keputusan Fase 5, [bagian 16 rancangan Looking Glass](rancangan/FASE5-LOOKING-GLASS.md#16-owner-decisions). **Diputuskan pemilik 23 Desember 2026:**
  - O-L1, versi Looking Glass: **B7** (stabil) di kedua sisi.
  - O-L9, risiko keamanan B7: **ya, dipakai**, dengan dua syarat: hanya program tepercaya di Windows itu, dan segera pindah begitu ada rilis yang sudah diperbaiki. Client B7 punya celah keamanan memori yang baru ditutup di B8 (masih versi uji coba), jadi program jahat di Windows itu mungkin bisa menjangkau akun Fedora pemilik.
  - O-L7, layar untuk RTX 3070 Ti: **kabel DisplayPort** dari kartu itu ke monitor yang sama; HDMI tetap ke motherboard. Monitornya Xiaomi G27i (P27FBB-RGGL). Lewat HDMI, monitor itu melaporkan 1920x1080 pada 60, 120, 144, dan 165 Hz (EDID, dibaca 23 Desember 2026); port DisplayPort-nya baru dari situs Xiaomi. Kabelnya baru dicolok setelah kartu terikat ke `vfio-pci`.
  - O-L5, layar VM terbuka otomatis saat VM menyala: **ya**, dengan sakelar per VM.
  - Yang lain tetap memakai usulan: O-L2 (pemilik membangun client dengan panduan), O-L3 (tanpa modul KVMFR), O-L4 (hak akses untuk administrator), O-L6 (keyboard dan mouse tetap di Fedora), O-L10 (layar emulasi dilepas saat finalisasi).
- [x] Tempat disk VM Windows 11. **Diputuskan pemilik 23 Desember 2026:** di SSD Fedora, sekitar 70 GB. SSD 512 GB tetap tidak disentuh. Sisa ruang saat keputusan dibuat: 84 GB dari 117 GB, termasuk sekitar 17 GB berkas kerja pengembangan yang dibersihkan sebelum VM dibuat.
- [ ] Audio Looking Glass B8. Panduan B8 (masih rilis kandidat) menyarankan audio lewat USB (`<redirdev bus='usb' type='spicevmc'/>`). Profil sekarang mengikuti "classic SPICE audio" dari B7 stabil. Pindah ke audio USB setelah B8 stabil butuh channel usbredir.
- [ ] Pemeriksaan ejaan (codespell). Catatan sebelumnya di sini keliru dan sudah dikoreksi setelah review (CB-1):
  - `meson test codespell` lolos, tapi hanya karena pola `*.md` dan `man/*.rst` di `tests/meson.build` tidak pernah diperluas. File `.md` di root dan halaman man tidak pernah benar-benar dicek. Ini bug upstream yang sudah lama ada dan layak dilaporkan ke upstream.
  - Yang benar-benar gagal adalah workflow GitHub `.github/workflows/codespell.yml`, yang berjalan di setiap pull request. Puluhan kata Indonesia di `README.md` dan `docs/*.md` dianggap salah ketik, misalnya "paket", "sistem", dan "modul".
  - Pilihannya: tambahkan `./README.md,./docs` ke `skip` di `.codespellrc` dengan komentar `# blueVM:` (sudah diuji reviewer: 0 temuan), matikan atau batasi workflow itu di fork, atau biarkan gagal.
- [ ] Nama file README. `README.md` upstream dipindah ke `README.virt-manager.md`, dan `README.md` diisi README blueVM. Perubahan ini sudah ada sebelum batch Fase 1–3. Akibatnya, setiap perubahan README dari upstream akan konflik saat merge (CB-7). Pilihannya:
  - Kembalikan `README.md` upstream dan pindahkan README blueVM ke `README.bluevm.md` atau `docs/README.md`. Merge jadi bersih.
  - Pertahankan seperti sekarang, dan catat `README.md` di ARSITEKTUR sebagai titik konflik yang diselesaikan manual.
- [x] Pasang Ryzen 5 5500GT dan RTX 3070 Ti (terpasang, dipastikan 22 Desember 2026). Langkah ini dibutuhkan untuk verifikasi akhir Fase 2–3 dan untuk Fase 4–6.
- [x] Jalur instalasi Fedora native. Selesai 22 Desember 2026: Fedora terpasang di SSD NVMe 119 GB tersendiri, bukan di SSD 512 GB. Rencana semula, dengan kedua jalur di [panduan dual boot](PANDUAN-DUALBOOT.md):
  - Jalur A, bila SSD berupa disk *legacy*: Windows 10 dipindah ke mode biasa lewat Safe Mode.
  - Jalur B, bila Windows berada di dalam *array*: Windows 11 dipasang ulang.
  - Jalurnya dipastikan dengan pengecekan read-only dari Fedora Live ([Tahap 2 panduan](PANDUAN-DUALBOOT.md#tahap-2-cek-jenis-disk-read-only)). Semua langkah dijalankan pemilik sendiri.
- [x] Flashdisk untuk Fedora Live (Fedora sudah terpasang). Catatan semula: satu-satunya flashdisk yang terdeteksi (29 GB, berlabel ESD-USB) berisi installer Windows, dan menulis Fedora ke sana akan menghapus isinya.
- [ ] Aktifkan XMP di BIOS supaya RAM berjalan di 3200 MT/s (sekarang 2400). Bandwidth RAM berpengaruh langsung ke performa iGPU.
