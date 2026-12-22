# Rancangan teknis Desktop Hardware blueVM

Dokumen ini adalah spesifikasi implementasi untuk **profil kompatibilitas perangkat keras desktop**, bukan fitur yang sudah berfungsi. Acuan uji spesifiknya adalah **Windows 11 + Valorant + Vanguard pada hardware acuan**. Tujuannya ialah konfigurasi yang koheren seperti desktop fisik bagi guest dan, berdasarkan pengujian yang sah, diterima oleh mekanisme keamanan aplikasi.

> **Batas kejujuran teknis:** `hidden KVM`, `vendor_id`, atau SMBIOS palsu saja tidak membuat VM tidak terdeteksi. Hypervisor modern dan pemeriksaan tingkat kernel dapat melihat CPUID, timing, firmware, model perangkat, driver, perilaku memori, serta fitur virtualisasi secara gabungan. Tidak ada rancangan yang wajar menjamin diterima oleh versi Vanguard yang ada sekarang atau nanti. Hasilnya wajib diuji ulang pada setiap perubahan profil/Windows/Vanguard dan dilaporkan per versi.

## 1. Hasil yang harus dicapai

Alur produk:

```
Audit host → resep perangkat desktop → validasi libvirt → instalasi Windows
→ driver resmi → pengukuran artifak → iterasi per kategori artifak
→ validasi Windows + Vanguard → snapshot profil dan laporan per versi
```

Target bukan `game.exe` berhasil dibuka. Konfigurasi akhir harus memenuhi:

1. Windows 11 aktif dan diperbarui; Secure Boot, TPM 2.0, VBS, HVCI, dan kernel isolation menyala.
2. Vanguard dan game membuka sesi permainan pada hardware acuan **tanpa pesan environment tidak didukung/VM yang dapat direproduksi** untuk build yang dites.
3. GPU menggunakan driver NVIDIA resmi yang tidak dimodifikasi, output gambar normal, input dan audio berfungsi tanpa injeksi mouse otomatis atau interference proses game.
4. Native Windows pada hardware yang sama menjadi baseline. Frame rate, frame time, latensi input/display, dan siklus VM/host diverifikasi. Tidak menonaktifkan mitigasi CPU, VBS/HVCI, atau IOMMU hanya demi performa.
5. Audit guest menyimpan apa yang masih menunjukkan KVM/QEMU/virtualisasi. Keberhasilan game **tidak** ditulis sebagai “undetectable”; istilahnya **hardware-coherent**, **tested on build X**, atau **blocked on build Y**.

Definisi acceptance untuk Valorant: **boot guest → launch → login → match latihan → ranked/unrated sesuai izin pengguna → exit → reboot → repeat**. Izin main dan akun milik pengguna diperlukan; jangan memakai akun orang lain atau membuat klaim keamanan akun tanpa bukti.

## 2. Kerangka kerja dan urutan keputusan

Empat aturan utama:

- **Tutup permukaan virtual yang tidak perlu terlebih dahulu.** Hilangkan perangkat instalasi, model perangkat virtual yang tidak dipakai, dan label hypervisor yang berada dalam kendali konfigurasi sebelum mempertimbangkan perubahan hypervisor.
- **Satu variabel per iterasi.** Ukur satu perubahan pada CPU, firmware, storage, atau device pada satu waktu; jangan menempelkan puluhan “tweak anti-VM”.
- **Kemampuan berdasarkan observasi guest.** Setiap item dimulai dari `observed baseline → change → guest evidence → regression/security result`. Status tidak boleh “selesai” karena XML dapat didefinisikan.
- **Opsi hypervisor eksternal adalah tangga terakhir.** Gunakan KVM/QEMU/libvirt/OVMF/swtpm distro dan driver vendor resmi sejauh memenuhi audit. Bila ada artifak yang tak dapat diubah lewat API resmi, tulis kemampuan yang dibutuhkan, uji patch minimal sebagai cabang eksperimen, lalu review keamanan dan beban maintenance secara terpisah. Tidak ada patch kernel guest, patch Vanguard, atau injeksi ke proses anti-cheat.

Matriks prioritas:

| Tahap | Permukaan yang ditangani | Bukti yang harus didapat |
|---|---|---|
| D0 | Baseline native dan VM minimal | Inventaris guest, error Vanguard, performa, dump/domain XML |
| D1 | Device final dan keamanan Windows | Driver masih asli, SB/TPM/VBS/HVCI aktif, perangkat instalasi hilang |
| D2 | CPU/firmware/topologi | Diff CPUID/MSR/timing dan SMBIOS/ACPI, hasil security guards |
| D3 | GPU/PCIe/USB/NVMe/jaringan | Pohon PCI/USB dan kaitannya dengan hardware yang beralih ke guest |
| D4 | Integrasi display/input/audio, host release | Fungsi lengkap dan siklus start/stop bersih |
| D5 | Valorant pada build spesifik | Protokol uji, error/lolos, laporan dan snapshot profil |
| D6 | Hanya jika stock stack buntu | Reproducer, gap report, patch minimal QEMU/KVM/OVMF di backend opsional |

D1–D4 boleh dikerjakan pada modul berbeda, tetapi tidak secara bersamaan mengedit file atau snapshot profil yang sama.

## 3. Inventaris sebelum mengubah konfigurasi

Simpan domain XML mentah, libvirt domcapabilities, PCI/IOMMU topology, dan versi Host/QEMU/libvirt/OVMF/swtpm/Linux/NVIDIA. Snapshot identitas harus **fresh-stable**, sekali sebelum migrasi ke profil Hardware dan sekali sesudahnya pada boot pertama yang bersih. Jangan memakai hasil yang diperoleh setelah software analisis/aplikasi dijalankan sebagai baseline.

Pada guest, kumpulkan dengan tool inventory yang haknya jelas:

| Permukaan | Bukti awal yang disimpan |
|---|---|
| Hypervisor | Leaf CPUID `0x40000000`, bit hypervisor, CPUID vendor/family/model, brand string, `HV_STATUS`, output `msinfo32`, ringkasan System Information |
| Kernel Windows | Fitur VBS/HVCI/Device Guard, driver aktif, Secure Boot state; dokumentasikan struktur debug bila ada, jangan memodifikasi kernel/aplikasi |
| Firmware | SMBIOS type 0/1/2/3, UUID versi/format, serial+iD perangkat yang sah, OEM strings, tabel firmware, keberadaan SLIC/MSDM dan kecocokan lisensi |
| ACPI | Daftar table, signature/OEM ID/OEM Table ID, facs/dsdt/ssdt dan properti perangkat platform. Simpan baseline, jangan asal menyalin isi firmware host |
| Timing | Rasio TSC, invariant TSC, latensi `CPUID`/`RDTSC(RDTSCP)`, timer Windows, hasil LatencyMon sebagai diagnostik, dan variasi pada rerun |
| PCI/PCIe | Vendor/device/class/subsystem/revision per function, hubungan bridge/root port, multipfunction slot, BAR/ROM, driver names, PCIe capabilities dan power management seperlunya |
| USB/jaringan | Pohon controller dan perangkat input, hub controller audio/video, MAC lokal yang sah, PCI/network model dan EEPROM seperlunya |
| Storage | Model/controller/revision/serial/NVMe namespace, cache/flush/TRIM, sector size, driver storage dan media type |
| Firmware trust | Attestation TPM/AIK/EK, PCR boot state, health certificate/Secure Boot state yang tersedia, bukan hanya “TPM 2.0 terdeteksi” |

Inventaris disebut **allowlisted measurement**: hanya read-only terhadap guest/host dan tidak membaca memory aplikasi pihak ketiga. User harus menyetujui pengumpulan diagnostik yang mengandung serial hardware atau identitas perangkat; redaction default saat diekspor.

Catat semua artifak sebagai `inventory item` dengan `source`, `observed`, `expected/rationale`, `control` (`qemu-kvm`, `libvirt`, `firmware`, `guest-config`, `host-policy`), `reproducer`, `before/after`, dan `status`. Jangan mengubah data mentah menjadi skor stealth.

## 4. Resep perangkat dan versi profil

`virtinst/bluevm/compatibility.py` mendefinisikan model seperti berikut (nama class dapat disesuaikan tanpa mengubah kontraknya):

```text
HardwareProfile(version, preset, hardware_fingerprint, policy=<declared options>)
DeviceInventory(observed devices, guest artifacts)
ArtifactFinding(surface, observation, control, test_reference, severity)
HardwareRecipe(schema_version, profile_version, devices, guest_policy)
CompatibilityReport(before, after, limitations, tested_versions)
```

Profil yang disimpan di marker metadata: `schema_version`, `hardware_profile_version`, nama preset hardware, fingerprint host, dan provisioning stage. `profile` memori yang ada sekarang tetap dibaca sebagai v1; migrasi ke skema berikutnya tidak menganggap semua v1 adalah Hardware Compatibility. Masukan fingerprint yang berbeda gagal-aman dan meminta re-audit, bukan cloning serial/UUID ke hardware lain.

Pembuat resep tidak terhubung ke host atau guest. Semua sumber host telah melalui `HostFS`/provider pengujian; semua pindai guest melalui inventory provider tersendiri. Definisi `Guest` final dan review diff dilakukan sebelum define. `qemu:commandline` bukan jalur utama; hanya dipakai pada rencana eksperimen yang mensyaratkan flag tertentu, divalidasi terhadap versi QEMU, dan ditampilkan secara eksplisit.

## 5. CPU, hypervisor, dan timing

### 5.1 CPUID dan topology

- Gunakan `host-passthrough` dengan model guest/topology sesuai core dan SMT yang dipin. Buktikan apakah libvirt/QEMU benar-benar mengemban family/model/cache information ke guest, bukan hanya melihat tag `host-passthrough` di XML.
- Audit leaf hypervisor, `KVMKVMKVM`, vendor ID Hyper-V, feature leaves, timing/frekuensi, LAPIC/x2APIC, PMU, invariant TSC, cache/TLB, dan informasi microcode/NMI yang kelihatan sesuai hak pengukuran.
- Bedakan parameter yang diperlukan Windows, VBS, dan driver NVIDIA dari parameter yang ditambahkan hanya untuk menyamarkan VM. Setiap opsi `hidden KVM`, Hyper-V vendor ID, disabling/enlightenment, CPU flag, atau timer harus punya field `functional_reason` dan `user_visible`.
- Vendor ID Hyper-V jangan otomatis dipalsukan. Opsi `kvm_hidden`/`vendor_id` hanya diuji jika ada data menunjukkan ia dibutuhkan. Hapus keterangan lama yang membesar-besarkan fungsi menyembunyikan hypervisor; itu hanya **mengurangi sinyal CPUID tertentu**, bukan penyembunyian komprehensif.
- `host-passthrough` bukan lisensi membawa semua MSR/timing secara fisik. Kalau ada perbedaan yang melekat pada stock KVM, tandai sebagai gap KVM dengan output kernel/QEMU minimal dan pengukuran; tidak disamarkan sebagai hardware issue.

### 5.2 Timer dan fitur Windows

- Uji boot dengan Hyper-V enlightenments dasar yang diperlukan Windows, tanpa kode `tick-skip`, HPET random, timer-disable, atau interrupt redo yang disalin dari tutorial.
- Ukur min/median/p95/p99/maksimum latency CPUID/RDTSC selama idle dan CPU/IO/GPU load. Bandingkan native dan VM dalam unit yang sama, dengan penentuan metode timing yang tidak memakai frekuensi emulasi sebagai referensinya sendiri.
- Jangan menghapus invariant TSC secara default atau mengubah TSC hanya demi membuat pengukuran “bagus”. Setiap manipulasi itu dapat memengaruhi VBS/watchdog dan memiliki tes hang/crash/performance.
- Kandidat timing ditempatkan dalam profil penelitian terpisah dari profil fungsional. Parameter yang tidak memiliki effect graph (`property → measurement → reason → result`) dilarang masuk default.

### 5.3 Firmware/TPM/Secure Boot

- Host Secure Boot dan Secure Boot guest tetap aktif. NVIDIA guest driver, virtualization security, dan update Windows tidak boleh dibypass.
- `swtpm` dipakai sebagai vTPM 2.0 melalui libvirt/OVMF. Tes kemampuan TPM 2.0, Secure Boot, VBS/HVCI, pembaruan Windows, serta aplikasi yang mensyaratkan TPM. Dokumentasikan sifat virtual TPM vs fTPM hardware yang mungkin terlihat oleh attestasi; software TPM tidak boleh diasumsikan setara hardware TPM. Backup state harus terenkripsi dan terikat pada profil, dengan recovery yang diuji.
- Windows activation memakai lisensi pengguna atau Digital License valid untuk instalasi itu. UUID/serial tidak disalin antar pengguna atau dijadikan bundled constant; verifikasi kebijakan lisensi pengguna.
- OVMF Secure Boot harus menjadi base. Jika tabel ACPI/SMBIOS membutuhkan perubahan, siapkan cabang firmware eksperimen dengan diff kecil, reproduksi boot+TPM attestation+VBS/HVCI+Secure Boot, dan versi hash. Jangan mengganti base firmware distro sampai gap terdokumentasi.

## 6. Perangkat bus, PCI, storage, USB, dan jaringan

### 6.1 GPU/PCIe

- Keluarga fungsi VGA + HDMI audio + controller GPU terkait dipetakan satu-multifunction bila memungkinkan. Multifunction dapat diperoleh lewat alokasi address perangkat libvirt/QEMU, bukan manipulasi ID ROM sembarang.
- Gunakan address root complex atau PCIe root port dengan model/capabilities yang disetujui hasil baseline+drivers. Function-level placement dipilih berdasarkan kemampuan stack dan pohon PCI yang terukur, bukan klaim bahwa satu nama root port cocok untuk semua hardware.
- Vendor/device/subsystem/revision GPU dibaca dari hardware pengguna itu sendiri. Pertahankan ID asli GPU atau gunakan passthrough device yang memang dipilih pengguna. ROM GPU yang memakai dump dari host perlu persetujuan, pencatatan hash, serta tes boot/driver.
- PCI class QEMU/virtio yang masih hadir hanya boleh bertahan karena fungsi yang dipilih, dan harus muncul di laporan. Jangan mengganti string `QEMU` di device driver bila tidak diperlukan oleh fungsi driver; untuk tiap gap, kaitkan dengan konfigurasi/model emulasi sebenarnya.

### 6.2 Storage/controller

- Disk virtual tetap merupakan opsi yang sah dan tidak boleh dinilai gagal hanya dari nama model. Jalur instalasi menggunakan ISO+virtio driver seperlunya; `desktop.xml` melepas VGA/ISO/perangkat sementara setelah validasi boot. Model/qcow2, NVMe emulasi, block device, atau disk/controller passthrough dipilih berdasarkan kebutuhan CPU/IO/security dan artifak yang terukur.
- Jika storage emulasi tetap menjadi hambatan fungsional setelah audit, rekomendasikan **secondary NVMe atau dedicated storage controller** yang tidak menampung Fedora/host. Tampilkan kebutuhan hardware khusus ini sebagai `dedicated-device`, bukan keharusan universal. Ukur model/thread/cache/queue/cache policy/4K alignment/discard/AIO/io_uring storage virtual terhadap native sebelum menyimpulkan perlu device tambahan.
- Physical disk passthrough wajib membaca dan menampilkan daftar partisi+mount+effects. Simpan backup data/guard untuk partisi host, boot ESP, dan disk dengan OS yang masih dipakai. **Jangan melewatkan SSD/ESP yang menampung Fedora atau OS host.** Hardware acuan membutuhkan disk terpisah untuk jalur ini; tidak boleh auto-select disk boot.
- Alternatif file/qcow2/NVMe emulasi harus dinyatakan profil terpisah; pengguna tidak boleh menduga virtual disk sama dengan physical NVMe. Serial storage hanya data milik pengguna yang disetujui, tidak serial vendor publik yang didapat dari internet.

### 6.3 USB/input/jaringan/audio

- Kandidat controller USB PCIe khusus untuk keyboard/mouse hanya dipilih jika audit perangkat input virtual menunjukkan kebutuhan dan hardware/IOMMU topology pengguna mendukung. Controller yang menyediakan boot/recovery input atau satu group dengan device penting host tidak boleh dipassthrough begitu saja. Konfirmasi device berhenti di host dan tersedianya input pemulihan.
- Mode direct output dan controller passthrough dibandingkan dengan mode Looking Glass/HID virtual pada matriks yang sama. Tidak ada automation input, injected mouse movement, filtering anti-cheat driver, atau patching aplikasi.
- NIC virtual dan model NIC passthrough diuji untuk pembaruan, gameplay, keamanan, dan efek pada host. Jika NIC virtual menjadi artifak terukur yang sulit dihindari, dokumentasikan NIC hardware khusus pada recipe `dedicated-device`; MAC harus lokal/unik dan ditampilkan kepada pengguna, bukan memakai OUI/identitas NIC orang lain.
- Audio HDMI lewat GPU untuk direct display. Audio Looking Glass harus diuji bersama perangkat integrasi yang terlihat. Setiap virtual audio device pada mode competitive harus di-declared, termasuk bila tidak digunakan game.

## 7. Integrasi firmware, host, dan provisi

`bluevm-host` dipisahkan menjadi:

```text
check [--json]                  lihat kemampuan dan artifak host
plan <recipe> --json            pratinjau efek IOMMU, disk, USB, policy
apply <recipe> --confirm        atomic best effort + rollback per resource
rollback <transaction-id>       undo resource ownership/policy changes
validate <recipe>               hardware paths dan preflight sebelum boot
```

- Resource lock GPU/USB/storage berlaku dalam transaksi. `check` tidak memerlukan root, `plan` menampilkan efek, `apply` meminta polkit dan konfirmasi risiko. Audit log tidak menyimpan secret, isi memory guest, atau kredensial pengguna.
- Perubahan IOMMU/bootloader memerlukan backup dan tes restore; helper tidak menghapus setting Windows atau boot host secara diam-diam. Hook QEMU tidak melakukan discovery libvirt, tidak menerima nama arbitrary dari guest, dan tidak memodifikasi file guest.
- `provisioning.py` hanya menerima transisi state dari evidence terstruktur (`install_completed`, `driver_verified`, `security_guard_pass`, `desktop_xml_defined`, `validation_pass`). Setiap langkah mempunyai rollback/resume handler; `create VM` tidak berarti selesai.
- Backup VM/profil/firmware state sebelum finalize. Artifact report menyimpan sedikit metadata pribadi dan disunting sebelum dibagikan. Tidak ada pengiriman data pengguna ke layanan luar secara otomatis.

## 8. Model ancaman dan izin pengguna

Dokumentasikan perbedaan:

1. **Hardware coherency:** guest mengalami perangkat yang ditujukan untuk fungsionalitasnya, tanpa default virtual yang tidak perlu.
2. **Virtualization disclosure:** menu blueVM menyatakan KVM/QEMU/libvirt, OVMF, vTPM, direct passthrough, devices mana yang virtual, dan opsi pengubah CPU/firmware yang aktif.
3. **Application acceptance:** hasil uji hanya dapat dikaitkan ke kombinasi hardware+versi OS+versi aplikasi+profil. Tidak ada label “Vanguard safe” yang permanen.

VM host tetap terisolasi; tidak ada mematikan driver signature, IOMMU security, Secure Boot, atau mitigasi CPU default. `hide KVM`, SMBIOS `sysinfo`, ACPI overrides, custom OVMF, patch KVM, PCI ROM override, dan penggantian string firmware masing-masing merupakan **opsi audit** yang memengaruhi trust model guest. Opsi ditampilkan sebelum digunakan dan dapat dimatikan sendiri tanpa menghapus VM.

Tidak ada program yang mencoba menonaktifkan Vanguard, merekayasa statusnya, menyembunyikan proses dari pengguna, atau mengganti file anti-cheat/driver. Pengguna memilih memainkan game mereka di VM dengan mengetahui kebijakan game; kegagalan pihak ketiga tidak otomatis dibenarkan dengan cheat atau bypass.

## 9. Tes per tahap

### Unit dan golden tests

- Validasi semua field recipe, UUID/serial lokal, pilihan model bus/device, cross-resource conflicts, fingerprint mismatch, unsupported targets, upgrade v1→v2, transactional rollback, dan profile diff.
- Golden `install.xml` dan `desktop.xml`, serta review tes fungsi default libvirt: `set_defaults()` tidak boleh memasukkan kembali device yang telah dihapus.
- Golden QEMU argv dibangun dari fixture, bukan host; fixture hanya fake sysfs/`HostFS`, fake inventory, dan fake executor. Tidak ada launch game, read host asli, `sudo`, maupun perubahan host.
- Security tests: capability boundaries helper, namespace guest XML tidak dipercaya, shell-safe arguments, IOMMU/disk guards, partial cleanup, dan resource rebind gagal.

### Guest baseline dan investigasi

Simpan runner pengukuran yang mengandung perintah read-only, hasil mentah, parser, dan versi tool. Ulang minimal lima kali untuk hasil noise/timing dan simpan median/range. Uji hipotesis bahwa `CPUID KVM adalah satu dari sejumlah artifak`; jangan menganggap semua perbedaan fatal.

Template matrix:

| Case | Baseline | Perubahan | Expected guest evidence | Keamanan/driver | Result |
|---|---|---|---|---|---|
| C-01 | hardware-coherent base | profil tanpa perangkat instalasi | tidak ada VGA/ISO/perangkat instalasi yang tidak perlu | Windows/updates/GPU lulus | pending |
| C-02 | stock `--host-passthrough` | opsi CPU/firmware yang dites | delta CPUID/firmware terdokumentasi | SB/VBS/HVCI tetap lulus | pending |
| C-03 | virtual disk | dedicated NVMe terpisah bila audit memerlukannya | storage final berfungsi dan efek passthrough terukur | host tidak kehilangan boot | pending |
| C-04 | input virtual | controller USB passthrough | pohon USB input sesuai rencana | recovery input tersedia | pending |
| V-01 | Stock Windows + Vanguard | Hardware Recipe versi tetap | launch/login/training/match/reboot | laporan per build lengkap | pending |
| V-02 | sama, setelah Windows/Vanguard update | recipe sama atau profil naik minor | regresi/keberhasilan terdokumentasi | status tidak diturunkan demi pass | pending |

### Acceptance runtime

1. Cold boot paling sedikit 3 kali dengan konfigurasi final; check SB/TPM/VBS/HVCI every boot.
2. NVIDIA signed driver tetap aktif, tidak ada Code 43 yang sedang disembunyikan, Windows Update selesai, baseline perf yang ditetapkan.
3. Buka Vanguard dan Valorant, masuk akun milik pengguna dengan persetujuan mereka, latihan dan satu mode permainan yang mereka pilih.
4. Catat error kode/teks, log software blueVM, waktu boot, langkah profil, dan exact build. Snapshot konsisten dipakai pada rerun. Keberhasilan build tertentu tidak dipromosikan ke build lain.
5. Reboot guest dan ulangi. Shutdown, biarkan GPU/USB kembali ke host sesuai profil, matikan/hidupkan host sesuai izin, lalu check keterisolasian hardware dan recovery.
6. Net result: `tested-supported`, `tested-blocked`, `not-tested`, atau `regressed` untuk **Valorant/Vanguard versi saat itu**. Jangan memakai “undetectable” atau “fully compatible” tanpa lingkup tersebut.

## 10. Fallback untuk artifak stock stack

Hanya setelah data D0–D5:

1. **Kemampuan libvirt/QEMU:** konfirmasi apakah opsi resmi mengontrol sumber artifak. Jika tidak, simpan signed request/konfigurasi minimal yang menampilkan gap tersebut. Pertimbangkan upstream capability request/patch kecil dengan regression test—bukan QEMU binary modifikasi anonim.
2. **OVMF:** uji perubahan tabel minimum sebagai backend eksperimen dengan build reproducible dan SB/VBS/TPM tests. Bedakan bagian platform yang perlu ada dari label vendor yang tidak mempunyai fungsi.
3. **KVM kernel:** jika timing/MSR atau leaf hypervisor tertentu belum dapat dibentuk melalui QEMU/libvirt, prototype modul/patch minimal pada kernel eksperimen dengan kode terbuka, review host stability/security dan opt-in upgrade. Jangan meletakkan patch ini sebagai default; patch proprietari/externally downloaded tidak boleh diperlakukan sebagai trusted driver.
4. **Batas kebijakan:** jika audit selesai namun Vanguard menolak VM berdasarkan kebijakan penyedia, dokumentasikan `application-policy blocked` dan jangan mencoba mengganggu mekanismenya. Opsi Windows native tetap tersedia.

Pilihan fork/patch QEMU/KVM/OVMF membawa beban patch set, hash, license, update path, reproducible build, source availability, dan security disclosure. Ia terpisah dari “blueVM default” sampai tes menunjukkan kebutuhan dan manfaatnya.

## 11. Urutan implementasi dan deliverable

| Milestone | Implementasi | Bukti sebelum lanjut |
|---|---|---|
| T0 | `artifacts.py`, inventory providers, profiler domain/QEMU, redaction/report schema | Fixture audit dan laporan native-vs-VM; zero host mutation |
| T1 | `compatibility.py`, profile v2, hardware fingerprints, device placement | Golden XML + driver/security boot on reference hardware |
| T2 | `provisioning.py`, wizard install→finalize→verify, cleanup, checkpoints | Failure injection, resume, rollback, full Windows provision |
| T3 | USB/storage/network/audio passthrough backends dan direct-output mode | Device trees, input/display/audio/network/storage pass |
| T4 | `hardware-validation.md` runner, native baseline, guarded compatibility gates | 3 cold boots + application matrix + performance comparison |
| T5 | Khusus gap yang terbukti: evaluasi/minimal patch stock stack | Published/gapped capability decision; not a default requirement |

T1 dapat memakai test driver. T0–T3 tidak diblokir oleh belum diizinkannya game test: bangun audit, profiling, rollback, dan injeksi kegagalan terlebih dahulu. T4 adalah pekerjaan yang membutuhkan hardware dan akun/izin pengguna; ia tidak boleh dilaporkan selesai sebelum dilakukan.

## 12. Instruksi untuk implementer

- Mulai dari T0, bukan dengan memasukkan semua opsi stealth dari internet. Gunakan daftar artifak sebagai backlog dan bisect satu kelas ketidakcocokan dari hasil pengukuran.
- Saat mengimplementasikan CPU/firmware, simpan before/after guest evidence dan tes Hyper-V/VBS/HVCI/NVIDIA. Tidak boleh menganggap flag `hidden` berarti semua identitas virtual hilang.
- Saat mengimplementasikan storage/USB, selalu uji kehilangan device di host, data partisi, input recovery, dan rollback rebind. Physical yang dipakai Fedora tidak boleh dipilih secara default.
- Bila Valorant masih mendeteksi VM, simpan kode error+build dan korelasikan dengan hasil audit sebelum mencoba tweak. Jangan randomly disable Hyper-V, VBS, TPM, device timing, atau mitigasi CPU hanya untuk melihat game berubah.
- Bila stock KVM tidak bisa menyediakan properti yang dibutuhkan, isi gap report terlebih dahulu: observasi, referensi format resmi, patch minimal yang mungkin, efek security/stability, regression test. Jangan mendeklarasikan “VM undetectable” setelah random patch.
- Setiap klaim mengenai Vanguard harus menyebut hardware fingerprint, Windows build, driver, Vanguard/game version, hardware-profile version, dan tanggal. Bila belum dites, tulis **belum diverifikasi**, bukan “pasti berhasil”.
