# blueVM

blueVM adalah aplikasi desktop Linux untuk menjalankan **Windows 11 di dalam VM** dengan **GPU NVIDIA yang diserahkan langsung ke VM** (GPU passthrough lewat VFIO), sementara desktop host Linux tetap berjalan di iGPU. Windows di dalam VM mendapat performa grafis yang mendekati native tanpa perlu dual boot.

Target penggunaan utamanya adalah **desktop Windows yang lengkap untuk aplikasi grafis dan perangkat keras yang menuntut**, termasuk Secure Boot, TPM 2.0, serta VBS/HVCI. blueVM mengintegrasikan profil perangkat keras, driver resmi, display, input, audio, USB, storage, dan pengujian aplikasi dalam satu alur yang dituntun. Sasaran akhirnya bukan sekadar VM yang dapat boot, melainkan Windows yang siap dipakai dan stabil.

Untuk jalur hardware-coherent yang menargetkan game kompetitif, blueVM mengaudit perangkat hypervisor dan perilaku CPU/firmware per perubahan terukur. Valorant/Vanguard dipilih sebagai target penerimaan khusus dengan hasil per build; driver kernel/aplikasi pihak ketiga tidak dimodifikasi. Lihat [spesifikasi teknis](docs/TEKNIK-DESKTOP.md). Statusnya masih direncanakan dan belum diverifikasi.

blueVM adalah fork dari [virt-manager](https://github.com/virt-manager/virt-manager). Fitur dasarnya diwarisi dari virt-manager: membuat VM, konsol, snapshot, storage, dan jaringan. blueVM menambahkan fitur yang sengaja tidak disediakan upstream, yaitu deteksi GPU dan IOMMU group, setup VFIO, pembagian RAM dengan hugepages, CPU pinning, dan integrasi Looking Glass.

> **Status:** pengembangan awal. Fase 1 dan 2 selesai: menu blueVM, Host Check, perencana RAM/CPU, dan pembuat XML profil VM. Wizard (Fase 3) dan helper `bluevm-host` (Fase 4) sudah ada kodenya, lulus tes sintetis, dan sudah dicoba di VM Fedora 45 dengan kartu tiruan dan tanpa Windows. Di hardware asli baru pemeriksaan host yang dijalankan; penyerahan GPU dan Windows 11 belum. Pengembangan berlanjut di Fedora ([PINDAH-KE-FEDORA.md](docs/PINDAH-KE-FEDORA.md)). Basis upstream: branch `main` per 20 Desember 2026, commit `12909e1ef`, setelah rilis v5.1.0. Status rinci ada di [docs/PROGRESS.md](docs/PROGRESS.md).

## Dokumen

| Dokumen | Isi |
|---|---|
| [docs/ARSITEKTUR.md](docs/ARSITEKTUR.md) | Konsep, keputusan teknis, komponen, pembagian RAM dan CPU, hardware acuan, aturan modifikasi kode |
| [docs/TEKNIK-DESKTOP.md](docs/TEKNIK-DESKTOP.md) | Rancangan hardware-coherent: audit artifak VM, perangkat final, dan uji Valorant/Vanguard per build |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Tahapan pengerjaan beserta file yang akan diubah |
| [docs/PROGRESS.md](docs/PROGRESS.md) | Checkpoint: pekerjaan yang sudah selesai dan diverifikasi, yang sedang berjalan, dan yang belum |
| [docs/rancangan/FASE4-BLUEVM-HOST.md](docs/rancangan/FASE4-BLUEVM-HOST.md) | Rancangan teknis Fase 4 (bahasa Inggris): `bluevm-host`, hook libvirt, dan tesnya. Fakta platformnya ada di [FASE4-FAKTA-PLATFORM.md](docs/rancangan/FASE4-FAKTA-PLATFORM.md) |
| [docs/rancangan/FASE5-LOOKING-GLASS.md](docs/rancangan/FASE5-LOOKING-GLASS.md) | Rancangan teknis Fase 5 (bahasa Inggris): layar Windows di jendela Fedora lewat Looking Glass. Belum diimplementasikan. Fakta platformnya ada di [FASE5-FAKTA-PLATFORM.md](docs/rancangan/FASE5-FAKTA-PLATFORM.md) |
| [docs/rancangan/FASE3-WIZARD.md](docs/rancangan/FASE3-WIZARD.md) | Rancangan teknis wizard Fase 3 (bahasa Inggris): dari pembuatan VM sampai Windows siap dipakai |
| [CLAUDE.md](CLAUDE.md) | Sasaran siap-pakai, cara kerja pengembangan, dan gerbang verifikasi untuk agen coding |
| [docs/PANDUAN-DUALBOOT.md](docs/PANDUAN-DUALBOOT.md) | Panduan orang awam memasang Fedora di samping Windows pada hardware acuan |
| [docs/BLUEVM-HOST.md](docs/BLUEVM-HOST.md) | Panduan orang awam menyiapkan Fedora untuk VM Windows: memasang blueVM, menyerahkan GPU ke VM, membatalkannya, dan apa yang dilakukan kalau layar gelap. Rincian yang jarang dipakai ada di [lampirannya](docs/BLUEVM-HOST-LAMPIRAN.md) |
| [docs/PANDUAN-WIZARD.md](docs/PANDUAN-WIZARD.md) | Panduan orang awam membuat VM Windows 11 dengan blueVM: memasang Windows dan drivernya, mengulang dari awal, menghapus VM, dan apa yang dilakukan kalau ada masalah |
| [docs/PINDAH-KE-FEDORA.md](docs/PINDAH-KE-FEDORA.md) | Panduan memindahkan pengembangan blueVM dari Windows ke Fedora, termasuk catatan untuk sesi Claude berikutnya |
| [README.virt-manager.md](README.virt-manager.md) | README asli virt-manager |

## Menjalankan dari source

blueVM berjalan di Linux. Dependensinya sama dengan virt-manager, jadi cara termudah adalah memasang paket `virt-manager` dari distro lebih dulu (di Fedora: `sudo dnf install virt-manager`), lalu menjalankan kode langsung dari folder ini:

```sh
./virt-manager --debug
```

Untuk mengembangkan UI tanpa hypervisor sungguhan, pakai test driver libvirt. Mode ini tidak mengubah konfigurasi host sama sekali:

```sh
./virt-manager --connect test://$PWD/tests/testdriver.xml
```

Menjalankan tes:

```sh
meson setup build
meson test -C build
```

## Sinkronisasi dengan upstream

Remote `upstream` menunjuk ke repo virt-manager. Untuk mengambil perubahan terbarunya ke branch `bluevm`:

```sh
git fetch upstream
git merge upstream/main
```

Sebelum merge pertama, selesaikan dulu keputusan CB-7 (nama file README, lihat [Butuh keputusan pemilik](docs/PROGRESS.md#butuh-keputusan-pemilik)), karena merge bisa konflik di `README.md`.

Lakukan secara rutin, minimal setiap ada rilis virt-manager baru. Konflik merge akan tetap kecil selama aturan di bagian "Aturan modifikasi kode" pada [docs/ARSITEKTUR.md](docs/ARSITEKTUR.md) diikuti.

Kalau sudah punya repo sendiri (misalnya di GitHub), daftarkan sebagai `origin`. Pekerjaan blueVM ada di branch `bluevm`; branch `main` tetap salinan virt-manager asli:

```sh
git remote add origin <url-repo-blueVM>
git push -u origin bluevm
```

## Lisensi

GPL-2.0-or-later, mengikuti virt-manager (lihat [COPYING](COPYING)). Artinya, kalau blueVM didistribusikan, source code-nya beserta semua modifikasinya wajib ikut tersedia dengan lisensi yang sama.
