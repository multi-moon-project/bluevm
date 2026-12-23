# Arsitektur blueVM

Dokumen ini menjelaskan apa yang dibangun blueVM, keputusan teknis di baliknya, dan aturan mengubah kode. Tahapan pengerjaannya ada di [ROADMAP.md](ROADMAP.md).

## Konsep

- VM menjalankan **Windows 11** dan mendapat **GPU NVIDIA secara penuh** lewat VFIO passthrough. Driver NVIDIA resmi berjalan di dalam Windows, sehingga performa grafisnya mendekati native.
- **Host Linux memakai iGPU** untuk desktop dan monitor utama.
- **RAM 32 GB dibagi tetap** antara host dan VM, dengan default 24 GB untuk VM.
- Layar VM bisa ditampilkan di monitor utama lewat **Looking Glass**, atau langsung di monitor yang dicolok ke GPU NVIDIA.

Contoh pemakaian: gaming, AI/CUDA, dan rendering di Windows, tanpa dual boot. Target rampungnya adalah **Windows 11 siap-pakai**: instalasi dituntun, driver GPU resmi aktif, firmware dan fitur keamanan berfungsi, perangkat desktop lengkap, dan aplikasi yang menuntut diuji di hardware acuan. Profil Desktop Hardware adalah jalur default menuju target tersebut, bukan fitur terpisah yang dibiarkan pada roadmap.

Perangkat virtual dibentuk dengan opsi KVM/QEMU/libvirt yang sah dan dapat direproduksi agar sesuai dengan kebutuhan Windows dan aplikasi desktop. blueVM tidak bergantung pada trik penghilangan identitas virtual. Perubahan identitas atau model perangkat harus mempunyai alasan fungsional, tes regresi, dan dokumentasi. Kebijakan aplikasi pihak ketiga bukan parameter desain: blueVM menguji skenario penggunaan sesuai ketentuan masing-masing serta melaporkan hasil positif dan negatif.

Host Linux hanya menjadi lapisan dasar yang mengatur hardware dan layar utama. VM berisi Linux tetap bisa dibuat karena fitur itu diwarisi dari virt-manager, tapi bukan fokus blueVM.

## Keputusan teknis

| Area | Keputusan | Alasan |
|---|---|---|
| OS host | Linux, dengan Fedora sebagai distro acuan | VFIO hanya ada di Linux. Paket KVM/QEMU/libvirt di Fedora selalu baru |
| OS guest (VM) | Windows 11 | Target utama blueVM. Windows 10 sudah melewati akhir dukungannya (14 Oktober 2025) |
| Hypervisor | KVM + QEMU, dipakai apa adanya | Paling matang untuk GPU passthrough |
| Manajemen VM | libvirt, dipakai apa adanya | API stabil dan sudah dipakai virt-manager |
| Basis aplikasi | **Fork virt-manager** | Lihat bagian berikutnya |
| Firmware VM | OVMF (UEFI) dengan Secure Boot, plus vTPM lewat swtpm | Syarat Windows 11 |
| Tampilan VM | Looking Glass (B7, rilis stabil terbaru), dipakai apa adanya | Layar VM tampil di monitor iGPU dengan latensi rendah |
| Lisensi | GPL-2.0-or-later | Mengikuti virt-manager |

## Kenapa fork virt-manager

virt-manager adalah GUI desktop paling dikenal untuk KVM/QEMU/libvirt. Sebagian besar panduan GPU passthrough (termasuk Arch Wiki) memakainya, dan proyeknya masih aktif: sekitar 100 commit dalam setahun terakhir, dengan rilis terbaru v5.1.0 (Agustus 2025). Dengan mem-fork-nya, blueVM langsung mendapat:

- Wizard pembuatan VM, konsol SPICE/VNC, snapshot, storage, jaringan, dan editor XML.
- Library `virtinst` yang sudah bisa menghasilkan semua XML yang dibutuhkan blueVM:

  | Kebutuhan blueVM | Sudah ada di |
  |---|---|
  | Passthrough PCI (GPU NVIDIA) | `virtinst/devices/hostdev.py` |
  | Hugepages | `virtinst/domain/memorybacking.py` |
  | CPU pinning (`vcpupin`, `emulatorpin`) | `virtinst/domain/cputune.py` |
  | Shared memory Looking Glass | `virtinst/devices/shmem.py` |
  | TPM 2.0 | `virtinst/devices/tpm.py` |

- Test driver libvirt (`tests/data/testdriver/testdriver.xml`) yang sudah berisi perangkat PCI lengkap dengan IOMMU group. Banyak fitur bisa dikembangkan tanpa hardware sungguhan.
- Kode Python + GTK3 yang cepat dimodifikasi.

Yang **belum** ada, dan menjadi pekerjaan blueVM:

- Membaca IOMMU group dan kelas PCI (`virtinst/nodedev.py` belum memparsingnya).
- Membaca topologi CPU host (`virtinst/capabilities.py` belum memparsingnya).
- Semua konfigurasi di sisi host (IOMMU, VFIO, hugepages).
- Wizard dan nilai default khusus passthrough.

**Kenapa fork, bukan berkontribusi ke upstream:** [DESIGN.md](../DESIGN.md) milik virt-manager menyatakan bahwa tuning performa dan konfigurasi khusus di host berada di luar cakupan mereka, padahal fitur inti blueVM justru ada di area itu. Meski begitu, perbaikan bug yang juga berlaku di upstream sebaiknya tetap dikirim ke upstream.

Alternatif yang dipertimbangkan:

| Kandidat | Alasan tidak dipilih |
|---|---|
| Proxmox VE | Distro server dengan UI web (Perl), tidak dirancang untuk desktop host di iGPU |
| Cockpit Machines | UI web yang berjalan sebagai plugin Cockpit, bukan aplikasi desktop |
| GNOME Boxes | Sengaja dibuat sederhana tanpa passthrough PCI, dan ditulis dalam Vala |
| Quickemu | Skrip Bash yang menjalankan QEMU tanpa libvirt, sulit dikembangkan menjadi aplikasi besar |
| Menulis dari nol | Paling lambat, karena semua fondasi di atas harus dibuat ulang |

## Komponen

```
Host Linux  ── iGPU ──► monitor utama
│
├── blueVM GUI (fork virt-manager, berjalan sebagai user biasa)
│     ├── libvirt API ─────────► membuat, menjalankan, menghentikan VM
│     └── pkexec ──► bluevm-host (helper root: IOMMU, VFIO, hugepages)
│
├── libvirt (virtqemud)
│     ├── hook qemu blueVM ────► dipanggil saat VM start/stop
│     └── QEMU + KVM ──► VM guest (Windows 11)
│                          ├── GPU NVIDIA (VFIO, akses langsung)
│                          └── Looking Glass host ──┐
│                                                   │ shared memory
└── Looking Glass client ◄──────────────────────────┘ (layar VM di monitor utama)
```

| Komponen | Asal | Hak akses | Tugas |
|---|---|---|---|
| blueVM GUI | Fork virt-manager (`virtManager/`, `virtinst/`, `ui/`) | User biasa | Host Check, wizard VM passthrough, profil, peluncur Looking Glass |
| `bluevm-host` | Baru | Root, lewat `sudo` atau pkexec/polkit | Memeriksa kesiapan host, lalu mengatur parameter kernel IOMMU, pengikatan GPU ke `vfio-pci`, hook libvirt, dan hugepages, masing-masing dengan pembatalannya ([panduan](BLUEVM-HOST.md)) |
| Hook libvirt `qemu` | Baru | Root (dijalankan libvirt) | Menolak VM blueVM yang mengambil perangkat milik host, mengalokasikan hugepages saat VM start, dan melepasnya saat VM berhenti. Dipasang `bluevm-host install-hooks` di `/etc/libvirt/hooks/qemu.d/bluevm` |
| libvirt, QEMU, KVM | Paket distro | Sistem | Menjalankan VM. GPU passthrough memakai `managed='no'`: libvirt tidak melepas atau memasang driver GPU. Semua fungsi kartu sudah terikat ke `vfio-pci` sejak boot lewat `bluevm-host setup-vfio` ([keputusan D-01 rancangan Fase 4](rancangan/FASE4-BLUEVM-HOST.md#8-gpu-ownership-before-vfio-d-01-analysis-and-decision)); kalau belum, libvirt menolak menyalakan VM |
| Looking Glass (client, host, KVMFR) | Upstream Looking Glass | User dan guest | Menampilkan layar VM di monitor utama |
| OVMF, swtpm | Paket distro | Sistem | UEFI + Secure Boot dan TPM 2.0 |

## Alur saat VM dinyalakan

1. Pengguna menekan **Start** di blueVM.
2. blueVM memeriksa prasyarat: semua fungsi GPU NVIDIA sudah terikat ke `vfio-pci` dan RAM cukup. Kesiapan Looking Glass menyusul di Fase 5.
3. libvirt memanggil hook `prepare begin`. Hook memeriksa bahwa VM tidak mengambil perangkat yang dibutuhkan host, lalu mengalokasikan hugepages untuk RAM VM.
4. libvirt menyerahkan fungsi GPU yang sudah terikat ke `vfio-pci` kepada QEMU, tanpa melepas atau memasang driver apa pun (`managed='no'`).
5. QEMU + KVM menyalakan VM, lalu driver NVIDIA di guest mengambil alih GPU.
6. blueVM membuka Looking Glass client di desktop host (menyusul di Fase 5).
7. Saat VM berhenti, hook `release end` melepas hugepages. GPU tetap terikat ke `vfio-pci`, jadi siap untuk start berikutnya. Kartu baru kembali ke driver host setelah `bluevm-host remove-vfio` dan restart.

Kalau ada fungsi GPU yang masih dipegang driver host, tab Setup tidak menyalakan VM. Start dari jalur lain ditolak hook dengan pesan "PCI device ... is driven by the host driver ...". Tanpa hook, atau kalau hanya fungsi selain gambar yang belum terikat, libvirt yang menolak dengan pesan "Unmanaged PCI device ... must be manually detached from the host". Jangan ikuti pesan libvirt itu dengan `virsh nodedev-detach` saat desktop berjalan. Itulah pelepasan driver di tengah sesi yang bisa membuat desktop macet, dan justru itu yang dihindari blueVM. Jalankan `bluevm-host check` dan ikuti sarannya, biasanya `setup-vfio` lalu restart.

Hanya VM yang XML-nya dibuat pembuat profil sejak W0 memakai `managed='no'`, untuk semua fungsi kartu, juga kalau fungsinya lebih dari dua. Kartu yang punya kontroler USB sendiri (biasanya untuk port USB-C) belum bisa dipakai blueVM: host selalu mengambil kontroler itu saat boot, jadi wizard menolak kartunya. VM yang dibuat sebelum W0 tidak diubah otomatis dan masih memakai `managed='yes'`.

## Alur membuat VM dan memasang Windows

Rancangannya ada di [FASE3-WIZARD.md](rancangan/FASE3-WIZARD.md), dan langkah untuk pengguna ada di [PANDUAN-WIZARD.md](PANDUAN-WIZARD.md). Jendelanya (`virtManager/bluevm/wizard.py`, `virtManager/bluevm/setup.py`) hanya menampilkan dan bertanya; semua keputusan ada di modul tanpa GTK (`virtinst/bluevm/wizard.py`, `virtinst/bluevm/provisioning.py`).

1. **Wizard.** Lima halaman mengumpulkan pilihan, dan setiap halaman diperiksa terhadap fakta host sebelum **Forward**. Sebelum **Create** tidak ada yang ditulis, kecuali pengguna menyetujui **Fix Permissions...**, yaitu izin (ACL) supaya QEMU bisa melewati folder ke berkas ISO. Perintah pembatalannya disimpan bersama VM.
2. **Create.** blueVM mencari sekali lagi VM lain yang memakai disk itu, membuat volume kalau diminta, lalu mendaftarkan VM di libvirt tanpa menyalakannya. Kalau satu langkah gagal, yang sudah dibuat dihapus lagi, dan sisa yang tidak bisa dihapus disebutkan.
3. **Catatan penyiapan.** Kemajuan pemasangan disimpan di `<metadata>` VM, di namespace `urn:bluevm:libvirt:provisioning:1.0` di samping penanda VM blueVM. Isinya yang dikerjakan blueVM dan jawaban pengguna tentang Windows; blueVM tidak memeriksa isi Windows. Kesiapan host tidak pernah disimpan, tetapi diperiksa ulang setiap kali. VM tanpa penanda blueVM tidak pernah diubah.
4. **Tab Setup.** Dari catatan itu tab ini menampilkan enam tahap (Install Windows, Drivers and updates, Display, Security, Finalize, Testing) dan memegang tombol Start. Syarat yang belum terpenuhi tidak bisa dilewati. Start pertama meminta libvirt mengosongkan variabel firmware, supaya sisa VM lama dengan nama yang sama tidak terpakai.
5. **Finalize** dan **Restore Setup Display.** Perubahan perangkat ditulis sekali jalan saat VM mati, lalu dibaca ulang. Kalau hasilnya berbeda dari yang direncanakan, XML sebelumnya dikembalikan.
6. **Start Over.** Hanya tersedia selama catatan menunjukkan Windows belum terpasang, dan tidak pernah untuk VM yang diadopsi lewat **Set Up This VM**. VM dihapus bersama variabel firmware dan TPM-nya. Volume disk hanya dihapus kalau blueVM yang membuatnya, pengguna mencentangnya, dan tidak ada VM lain yang memakainya.

## Pembagian resource

### RAM (total 32 GB)

Dengan GPU passthrough, seluruh RAM VM dikunci di RAM fisik selama VM menyala, karena GPU membaca dan menulis langsung ke memori VM (DMA). Karena itu pembagiannya bersifat tetap, tanpa ballooning atau overcommit.

| Bagian | Profil default | Profil seimbang | Catatan |
|---|---|---|---|
| VM | **24 GB** | 16 GB | Dari hugepages, dikunci selama VM menyala |
| Host Linux + desktop | ~5,5–7 GB | ~13,5–15 GB | Termasuk overhead proses QEMU dan Looking Glass client |
| iGPU | ~0,5–2 GB | ~0,5–2 GB | Memori grafis iGPU diambil dari RAM sistem. Besarnya diatur BIOS; lihat [Hardware acuan](#hardware-acuan) |
| Looking Glass | 32–128 MB | 32–128 MB | Lihat rumus di bawah |

Ukuran shared memory Looking Glass dihitung dari `lebar × tinggi × 4 × 2` byte, diubah ke MB, ditambah 10 MB, lalu dibulatkan ke atas ke pangkat dua. Hasilnya 32 MB untuk 1080p, 64 MB untuk 1440p, dan 128 MB untuk 4K.

Strategi hugepages:

- **Default (dinamis):** hook mengalokasikan halaman 2 MB saat VM start (24 GB = 12.288 halaman) dan melepasnya saat VM berhenti. Kalau alokasi gagal karena RAM terfragmentasi, hook menjalankan kompaksi memori lalu mencoba sekali lagi. Kalau masih gagal, VM batal start dengan pesan yang jelas. Kompaksi dan pencadangan memory tidak dilakukan secara membabi buta; simpan hasil validasi, sertakan rollback, dan hentikan proses secara aman jika resource tidak dapat dipulihkan.
- **Mode terjamin (opsional):** halaman 1 GB dicadangkan lewat `bluevm-host` pada memori yang disetujui pengguna. Penjadwalan resource melalui parameter kernel (`default_hugepagesz=1G hugepagesz=1G hugepages=24`) dapat ditawarkan sebagai opsi lanjutan setelah memeriksa kebutuhan host dan tersedianya rollback; bukan syarat default dan tidak boleh mengorbankan boot host. Perubahan parameter kernel hanya dengan konfirmasi serta uji keamanan boot.

### CPU

- Sisakan minimal satu core fisik, beserta thread SMT-nya, untuk host dan thread emulator QEMU (`emulatorpin`). Sisanya untuk VM.
- Pasangkan vCPU per core fisik: kedua thread SMT dari satu core diberikan ke VM bersama-sama, dan topologi guest (`cores` × `threads`) mengikuti host.
- CPU Intel hybrid (P-core + E-core): VM di P-core, host di E-core.
- AMD dengan dua CCD (Zen 3 ke atas): VM di satu CCD (pilih CCD yang punya 3D V-Cache bila ada), host di CCD lainnya. Pemisahan ini sebenarnya mengikuti domain cache L3: CCD pada Zen 3 dan sesudahnya, atau L3 satu socket pada host multi-socket. Pada AMD Zen, Zen+, dan Zen 2 (family 17h), setiap CCX punya L3 sendiri, jadi aturan umum yang berlaku: host menyimpan satu core. Kalau capabilities tidak memuat `<signature>` CPU, setiap bank L3 dianggap satu domain.
- Topologi dibaca dari XML capabilities libvirt (`<host><topology>`, `<cache>`, serta vendor dan family CPU), dan jenis core Intel hybrid dari sysfs, sehingga blueVM bisa mengisinya otomatis. Lewat koneksi remote atau test driver, P-core dan E-core tidak bisa dibedakan, jadi rencana untuk CPU Intel membawa peringatan.
- Strategi bisa dipaksa lewat `plan_cpus(strategy=...)`, misalnya "semua core kecuali satu" di host dengan beberapa L3. Wizard nantinya menawarkan pilihan ini dan menampilkan peringatan rencana.

## Konfigurasi VM target

Berikut cuplikan bagian penting dari XML yang akan dihasilkan wizard blueVM untuk [hardware acuan](#hardware-acuan) (Ryzen 5 5500GT + RTX 3070 Ti, monitor 1080p). Ini bukan XML lengkap.

```xml
<domain type='kvm'>
  <name>win11-nvidia</name>
  <memory unit='GiB'>24</memory>
  <memoryBacking>
    <hugepages/>
  </memoryBacking>
  <vcpu placement='static'>10</vcpu>
  <cputune>
    <!-- Diisi otomatis dari topologi CPU host. Nilai ini contoh untuk 5500GT
         dengan pasangan SMT (0,6) (1,7) ... (5,11): VM di core 1-5, host di core 0 -->
    <vcpupin vcpu='0' cpuset='1'/>
    <vcpupin vcpu='1' cpuset='7'/>
    <vcpupin vcpu='2' cpuset='2'/>
    <vcpupin vcpu='3' cpuset='8'/>
    <vcpupin vcpu='4' cpuset='3'/>
    <vcpupin vcpu='5' cpuset='9'/>
    <vcpupin vcpu='6' cpuset='4'/>
    <vcpupin vcpu='7' cpuset='10'/>
    <vcpupin vcpu='8' cpuset='5'/>
    <vcpupin vcpu='9' cpuset='11'/>
    <emulatorpin cpuset='0,6'/>
  </cputune>
  <os firmware='efi'>
    <type arch='x86_64' machine='q35'>hvm</type>
    <firmware>
      <feature enabled='yes' name='secure-boot'/>
      <feature enabled='yes' name='enrolled-keys'/>
    </firmware>
  </os>
  <features>
    <acpi/>
    <apic/>
    <hyperv>
      <relaxed state='on'/>
      <vapic state='on'/>
      <spinlocks state='on' retries='8191'/>
    </hyperv>
    <smm state='on'/>
  </features>
  <cpu mode='host-passthrough' check='none'>
    <topology sockets='1' dies='1' cores='5' threads='2'/>
  </cpu>
  <devices>
    <!-- GPU NVIDIA: semua fungsi kartu itu sendiri (VGA + audio HDMI), sudah terikat ke vfio-pci sejak boot. Bridge di IOMMU group yang sama tetap di host -->
    <hostdev mode='subsystem' type='pci' managed='no'>
      <source><address domain='0x0000' bus='0x01' slot='0x00' function='0x0'/></source>
    </hostdev>
    <hostdev mode='subsystem' type='pci' managed='no'>
      <source><address domain='0x0000' bus='0x01' slot='0x00' function='0x1'/></source>
    </hostdev>
    <tpm model='tpm-crb'>
      <backend type='emulator' version='2.0'/>
    </tpm>
    <!-- Looking Glass: input, clipboard, dan audio lewat SPICE, gambar lewat shared memory -->
    <graphics type='spice' autoport='yes'/>
    <channel type='spicevmc'>
      <target type='virtio' name='com.redhat.spice.0'/>
    </channel>
    <sound model='ich9'>
      <audio id='1'/>
    </sound>
    <audio id='1' type='spice'/>
    <video><model type='none'/></video>
    <input type='mouse' bus='virtio'/>
    <input type='keyboard' bus='virtio'/>
    <shmem name='looking-glass'>
      <model type='ivshmem-plain'/>
      <size unit='M'>32</size>
    </shmem>
    <!-- balloon tidak berguna karena RAM VM dikunci -->
    <memballoon model='none'/>
  </devices>
</domain>
```

Aturan pembuat XML profil (`build_guest()` di `virtinst/bluevm/profile.py`):

- Pembuat XML tidak mengubah apa pun di host. Ia tidak membuat, menyalakan, atau me-refresh storage pool. Disk atau ISO yang sudah menjadi volume sebuah pool dipakai sebagai volume. Di koneksi lokal, file lain dipakai langsung sebagai `<source file>`. Di koneksi remote hanya volume pool yang diterima.
- Format disk dan ISO diperiksa sebelum XML dibuat, karena disk yang dipasang dengan format salah memperlihatkan isi mentah file image kepada guest, dan Windows Setup dapat menimpanya. Setiap penolakan memakai pesan berterjemah.
  - Di luar storage pool, disk VM harus berupa block device (dipakai sebagai raw tanpa dibaca) atau file biasa yang byte awal dan 512 byte terakhirnya dibaca blueVM. Header qcow2 menjadi qcow2 dengan syarat image mandiri di bawah, dan data yang tidak cocok dengan format lain menjadi raw.
  - Ditolak sebagai disk VM: QCOW v1, QED, VMDK (sparse, COWD, serta descriptor menurut aturan `vmdk_probe()` QEMU atau yang diawali `# Disk DescriptorFile`), VDI, VHD dengan salinan footer di awal file (dinamis atau differencing), VHDX, Parallels, Bochs, cloop, UML COW, dan LUKS (saran: `qemu-img convert -O qcow2`); image ISO 9660 (saran: pakai sebagai ISO Windows atau ISO virtio-win); VHD fixed, yaitu file yang 512 byte terakhirnya berupa footer `conectix` dengan tipe disk 2 (saran: `qemu-img convert -f vpc -O qcow2`); file yang diakhiri footer VHD bertipe lain tanpa salinan footer di awal, yaitu VHD rusak yang tidak dapat dibuka QEMU (tanpa saran `qemu-img`); arsip dan file terkompresi tar/OVA, ZIP, gzip, xz, bzip2 (level 1–9), Zstandard, dan 7-Zip (saran: ekstrak image disk-nya dulu); file yang tidak dapat dibaca; URL yang bukan volume pool; serta direktori (juga lewat symlink), FIFO, socket, dan character device.
  - Image qcow2 harus berversi 2 atau 3, mandiri, dan tidak terenkripsi, sebagai disk VM maupun sebagai ISO: di luar pool, dan sebagai volume bertipe file di koneksi lokal yang dilaporkan libvirt sebagai qcow2 bila file-nya dapat dibaca (lihat sub-butir volume qcow2 di bawah). Di luar pool, file yang diawali magic qcow2 QEMU (`QFI` lalu byte 0xfb) dengan versi 0 atau 4 ke atas ditolak untuk semua peran dengan pesan yang menyebut versinya; file yang terlalu pendek untuk memuat seluruh field versi dihitung sebagai versi 0. Versi 1 adalah QCOW v1: ditolak sebagai disk VM (daftar di atas) dan dipakai sebagai raw untuk ISO. QEMU hanya membuka qcow2 versi 2 dan 3. Namun libvirt mem-parse disk berformat qcow2 saat VM dinyalakan tanpa memeriksa versinya: ia me-resolve backing file yang disebut header versi apa pun dan external data file setiap versi kecuali 2, lalu memberi QEMU akses ke file-file itu sebelum QEMU menolak image-nya. Ditolak juga:

    - `crypt_method` selain 0 (AES, LUKS, atau metode lain), karena blueVM tidak menyiapkan secret yang dibutuhkan QEMU;
    - backing file, yaitu bila offset dan panjang nama backing file di header sama-sama bukan 0 (aturan `qcow2_do_open()` QEMU dan `qcowXGetBackingStore()` libvirt);
    - external data file (bit `QCOW2_INCOMPAT_DATA_FILE` pada qcow2 versi 3).

    File yang disebut di dalam image menentukan file host mana yang dibuka QEMU, dan libvirt memberi QEMU akses ke rantai backing yang ditemukannya di image. Saran: untuk versi lain, periksa asal image atau pakai image lain; untuk enkripsi, dekripsi image ke image baru; untuk backing file atau data file, bila image tepercaya, ratakan dulu ke image baru, misalnya dengan `qemu-img convert -O qcow2`.
  - Volume pool yang XML-nya memuat `<encryption>` (format apa pun, termasuk `luks` dan `qcow`) ditolak untuk semua peran, di koneksi lokal maupun remote, termasuk volume jaringan dan snapshot LV; pesan enkripsi juga yang muncul bila volume itu sekaligus memuat `<backingStore>`. Volume yang XML-nya memuat `<backingStore>` juga ditolak untuk semua peran, di koneksi lokal maupun remote, termasuk volume jaringan, kecuali snapshot LV. Snapshot LV adalah volume bertipe block di pool `logical`; backend logical libvirt mengisi `<backingStore>` snapshot dengan LV asalnya (origin). Snapshot LV diterima untuk semua peran, juga di koneksi remote, karena setiap volume block dipasang sebagai raw, sehingga QEMU hanya membuka node device-mapper snapshot itu dan tidak membuka LV asalnya; saran `qemu-img convert -O qcow2` pun tidak berlaku untuk LV. Volume bertipe file di pool `logical` tetap ditolak, begitu pula volume block yang memuat `<backingStore>` di pool jenis lain (`dir`, `fs`, `netfs`, `disk`, `iscsi`, `scsi`, `mpath`, `zfs`, atau `vstorage`). Volume berformat `dir` ditolak untuk semua peran, juga di koneksi remote. Volume berformat `iso` ditolak sebagai disk VM (saran: pakai sebagai ISO Windows atau ISO virtio-win).
  - Volume bertipe file di koneksi lokal yang dilaporkan libvirt sebagai raw atau tanpa format (`none`, `unknown`, atau tanpa elemen format) diperiksa sebagai disk VM dengan aturan di atas bila file-nya dapat dibaca; symlink diikuti ke file tujuannya. Alasannya, probe libvirt melaporkan VHDX, descriptor VMDK, LUKS, arsip, VHD fixed, serta qcow2 dengan versi selain 2 atau 3 (juga file yang terlalu pendek untuk memuat seluruh field versi) sebagai raw.

    Bila file volume seperti itu diawali magic qcow2 QEMU dengan versi 2 atau 3, volume ditolak. Probe libvirt mengenali qcow2 versi 2 dan 3, jadi header itu muncul setelah refresh pool terakhir: image qcow2 menggantikan file-nya, atau guest dari disk raw menulisnya. Header yang ditulis guest tidak boleh menentukan format disk. Pesannya meminta pengguna memeriksa asal image, lalu me-refresh pool bila file itu memang image qcow2, dengan tombol refresh di tab Storage pada Connection Details virt-manager atau dengan perintah yang ditulis di akhir pesan setelah titik dua: `virsh -c <URI koneksi> pool-refresh --pool=<nama pool>`. URI dan argumen `--pool=` di-quote untuk shell, misalnya `virsh -c qemu:///system pool-refresh '--pool=my images'`.

    - Perintah itu menyebut URI koneksi karena `virsh` yang dijalankan user biasa tanpa `-c` biasanya terhubung ke `qemu:///session`, bukan ke `qemu:///system` yang dipakai blueVM.
    - Nama pool menjadi satu kata `--pool=<nama>`, sehingga nama yang diawali `-` tidak terbaca sebagai opsi, dan tidak ada tanda baca kalimat yang menempel pada perintah.

    Setelah refresh, libvirt melaporkan volume itu sebagai qcow2 dan blueVM memeriksa header-nya dengan aturan volume qcow2 di bawah.

    Header qcow2 dengan versi lain (misalnya 0 atau 4, termasuk file yang terlalu pendek untuk memuat seluruh field versi, yang dihitung sebagai versi 0) ditolak dengan pesan yang menyebut versinya, tanpa saran refresh: libvirt dan QEMU tidak mendukung versi itu, jadi volume tetap dilaporkan raw setelah refresh apa pun.
  - Volume bertipe file di koneksi lokal yang dilaporkan libvirt sebagai qcow2 dibaca header-nya bila file-nya dapat dibaca (symlink diikuti ke file tujuannya), untuk semua peran (disk VM, ISO Windows, dan ISO virtio-win). File-nya harus diawali magic qcow2 QEMU (`QFI` lalu byte 0xfb) dengan versi 2 atau 3. Selain itu volume ditolak dengan salah satu dari dua pesan:

    1. Probe libvirt hanya membandingkan `QFI` dan versinya, dan hanya memeriksa ISO dan VDI lebih dulu. Karena itu file yang diawali `QFI` dengan byte keempat selain 0xfb dan versi 2 atau 3 tetap dianggap qcow2 setelah refresh apa pun, kecuali file itu juga memuat descriptor ISO 9660 (`CD001` di offset 32769) atau signature VDI dengan versi VDI 0x00010001 (offset 64). Untuk file seperti itu pesannya menyatakan bahwa file itu bukan image qcow2 yang dibuka QEMU dan bahwa refresh pool tidak membantu, lalu meminta pengguna memeriksa asal image (guest dari disk raw dapat menulis header seperti itu) dan memakai image lain.
    2. Semua file lain mendapat pesan bahwa libvirt melaporkan qcow2 tetapi file-nya tidak memiliki header qcow2 versi 2 atau 3, tanpa menyebut versinya: QCOW v1, header `QFI` dengan versi 0, 1, atau 4 ke atas, file yang terlalu pendek untuk memuat seluruh field versi, header `QFI` yang juga memuat descriptor ISO 9660 atau signature VDI tadi, dan data lain. Pesan itu meminta pengguna memeriksa asal image (guest dari disk raw dapat menimpa header qcow2), me-refresh pool, atau memakai image lain. Refresh dilakukan dengan tombol refresh di virt-manager atau dengan perintah `virsh -c <URI koneksi> pool-refresh --pool=<nama pool>` di akhir pesan, seperti di atas; setelah refresh libvirt melaporkan format yang dilihat probe-nya.

    Alasannya, saat VM dinyalakan libvirt mem-parse file disk berformat qcow2 apa pun isinya. Ia me-resolve backing file yang disebut header QCOW v1, header `QFI` lain, dan header versi apa pun, serta external data file setiap versi kecuali 2, lalu memberi QEMU akses ke file-file itu sebelum QEMU menolak image yang bukan qcow2 versi 2 atau 3. Penolakan QEMU itu tidak mencegah libvirt membuka file host lain.

    Header qcow2 versi 2 atau 3 kemudian tunduk pada aturan qcow2 mandiri di atas (`crypt_method`, backing file, dan external data file). XML volume libvirt sama sekali tidak menampilkan external data file, dan menampilkan enkripsi serta backing file hanya sesuai header pada refresh pool terakhir. libvirt juga me-refresh pool saat pool dinyalakan dan saat daemon storage-nya (misalnya `virtstoraged`) mulai lagi, dan setelah refresh header yang ditulis guest dari disk raw pun dilaporkan sebagai qcow2.

    Format qcow2 dari libvirt tetap dipakai tanpa membaca file bila file tidak dapat dibaca, bukan file biasa, atau koneksinya remote.
  - Format dari libvirt tetap dipakai tanpa membaca file dalam kasus berikut:

    - file volume tidak dapat dibaca, misalnya image milik root di `/var/lib/libvirt/images` pada `qemu:///system`. Header volume qcow2 seperti itu tidak diperiksa, jadi versi lain, enkripsi yang muncul setelah refresh terakhir, dan external data file di dalamnya tidak terdeteksi;
    - file volume bukan file biasa;
    - koneksinya remote;
    - volume block, termasuk snapshot LV;
    - format lain selain raw dan qcow2 yang dilaporkan libvirt, misalnya `qcow`, `vmdk`, atau `qed`, kecuali `iso`, yang ditolak sebagai disk VM;
    - volume jaringan rbd, gluster, atau iscsi-direct (raw bila libvirt tidak melaporkan format).
  - ISO di luar pool hanya dibaca untuk mengenali qcow2 (selain itu raw, karena cdrom read-only) dan tunduk pada aturan qcow2 di sub-butir pertama di atas, termasuk aturan versi. ISO yang berupa volume memakai format dari libvirt; file-nya hanya dibaca bila libvirt melaporkannya sebagai qcow2 (sub-butir volume qcow2 di atas). URL yang bukan volume dipakai sebagai ISO jaringan tanpa pemeriksaan, seperti di upstream. Direktori, di dalam maupun di luar pool dan juga lewat symlink, ditolak sebagai disk maupun ISO karena libvirt baru menolaknya ketika VM dinyalakan.
  - Catatan: di luar pool, header qcow2 tetap menentukan format. Image yang pernah dipakai sebagai disk raw oleh guest yang tidak tepercaya sebaiknya tidak dipakai ulang sebagai disk blueVM di luar pool. Backing file, data file, enkripsi, dan versi qcow2 selain 2 atau 3 memang ditolak, jadi tidak ada file host lain yang dibuka, tetapi metadata qcow2 yang ditulis guest tetap menentukan isi yang dilihat VM. Hal yang sama berlaku untuk volume pool yang dilaporkan libvirt sebagai qcow2 dan file-nya dapat dibaca blueVM.
- Sound card ich9 dengan audio SPICE hanya ditambahkan kalau Looking Glass dipakai. XML-nya sama dengan "classic SPICE audio" di panduan Looking Glass B7. Tanpa Looking Glass, VM tidak punya perangkat suara.
- Kalau domcaps menyatakan QEMU tidak mendukung grafis SPICE atau channel `spicevmc`, XML tidak dibuat dan muncul pesan error.
- RAM VM di bawah 4 GiB atau vCPU kurang dari 2 (minimum Windows 11), serta ISO Windows tanpa ISO virtio-win, tidak menghentikan pembuatan XML. Peringatannya dikumpulkan di `BlueVMGuest.warnings`.
- Penanda `<bluevm:vm>` menyimpan nama preset di atribut `profile` hanya kalau RAM VM sama dengan ukuran preset itu. Ukuran lain ditandai `custom`. Versi penanda dibaca dengan `marker_version()`.

Panduan lama sering memakai `<kvm><hidden state='on'/>` dan `vendor_id` palsu untuk menghindari error Code 43. Keduanya **tidak diperlukan** lagi sejak driver NVIDIA R465. Keduanya juga **bukan penyembunyian VM lengkap**: hanya berpotensi mengubah sinyal CPUID tertentu. Penggunaan untuk audit kompatibilitas harus menjadi opsi terukur sesuai [rancangan teknis](TEKNIK-DESKTOP.md#5-cpu-hypervisor-dan-timing), dengan tes VBS/HVCI, driver, stabilitas, dan disclosure kepada pengguna.

### Profil Desktop Hardware: kontrak implementasi

Profil ini adalah jalur **Desktop Hardware** yang terintegrasi dengan wizard. Profil ini mengutamakan koherensi hardware serta dapat menyertakan opsi audit hypervisor yang dinyatakan secara terbuka; bukan sekadar profil performa atau klaim stealth. Fondasinya tetap chipset Q35, UEFI/Secure Boot, vTPM 2.0, dan `host-passthrough` dengan VBS/HVCI aktif. Implementasinya dibagi menjadi empat artefak yang diuji bersama:

1. **Model profil (`virtinst/bluevm/compatibility.py`).** Menerima perangkat keras yang terdeteksi, pilihan display/input/audio/storage, dan rencana resource. Mengeluarkan opsi profile berversi serta laporan perubahan yang dapat ditampilkan sebelum XML didefinisikan. `ProfileOptions` mengaktifkan profil desktop terintegrasi; preset balanced dan compute menggunakan pipeline yang sama dan hanya mengubah resource/perangkat yang relevan.
2. **Audit perangkat dan firmware.** Bandingkan seluruh domain XML awal/final terhadap inventory: SMBIOS/ACPI, CPU/cache/topology/timing, slot dan fungsi GPU, storage dan controller-nya, USB/input, jaringan, sound/display, channel, dan virtio. GPU beserta audio HDMInya dipasang sebagai multifunction dalam satu slot jika didukung. Hilangkan VGA instalasi, CD-ROM, dan perangkat sementara sesudah Windows/driver berfungsi. Storage akhir memakai model perangkat yang didukung Windows dan sesuai target desktop; jangan membiarkan kebutuhan instalasi menjadi konfigurasi permanen tanpa penjelasan.
3. **Orchestrasi (`virtinst/bluevm/provisioning.py`, UI wizard, dan `bluevm-host`).** Pisahkan tahap validasi, persiapan host, instalasi Windows, pemasangan driver/integrasi, finalisasi perangkat, serta validasi. Simpan status yang aman untuk dilanjutkan sesudah reboot dan rollback pada kegagalan. Pembuat XML tetap read-only terhadap host; semua perubahan sistem hanya lewat operasi helper yang eksplisit, terautentikasi polkit, dan memiliki undo.
4. **Laporan kompatibilitas (`docs/COMPATIBILITY.md`, template laporan mesin).** Simpan versi host/QEMU/libvirt/Windows/driver/profil serta konfigurasi pengujian. Uji Windows Update, VBS/HVCI, akselerasi GPU, display/input/audio/USB/network/storage, dan aplikasi grafis maupun pemeriksaan lingkungan perangkat keras. Gunakan Windows native sebagai baseline performa dan kualitas interaktif. Kemampuan pihak ketiga yang gagal tetap merupakan hasil yang perlu dicatat, bukan pengganti pengujian.

Aturan perubahan perangkat:

- Tentukan model perangkat berdasarkan fungsi pengguna dan kompatibilitas driver, bukan sekadar kemiripan nama virtual. Setiap perubahan SMBIOS, firmware, CPU timing/APIC/interrupt, cache, dan topology harus disertai sumber teknis serta tes positif dan regresi. Nilai identitas OEM hanya boleh dipakai bila pengguna berhak menggunakannya.
- Gunakan USB/input passthrough yang sah untuk controller atau perangkat yang memang diperlukan. Sediakan audio melalui HDMI pada sambungan langsung atau pipeline Looking Glass/SPICE yang berfungsi; validasi keduanya sebagai bagian dari profil, bukan perangkat tambahan yang dibiarkan rusak.
- Jangan mengganggu proses keamanan atau mekanisme aplikasi pihak ketiga, dan jangan menjual opsi sebagai bypass deteksi. Dokumentasikan semua opsi, alasan fungsional yang sah, dan perilaku yang masih bergantung pada KVM/QEMU/libvirt.
- Tiap perubahan golden XML harus menunjukkan alasan perbedaan perangkat. Tambahkan tes reaksi terhadap perangkat yang tidak didukung, migrasi versi profil, dan perubahan hardware. Tidak ada penambahan patch hipervisor invasif tanpa kebutuhan fungsional, reproducer, dan tes.

Refactor `profile.py` menjadi entry point orkestrasi builder yang kecil; pangkal konfigurasi saat ini boleh dipindah ke modul perangkat terpisah sesuai tanggung jawabnya. File `.py` baru didaftarkan ke meson, tes pembanding XML disimpan di `tests/data/bluevm/compare/`, dan pengujian hardware menggunakan root filesystem palsu agar test driver tidak menyentuh host. Gerbang lengkap ada di [CLAUDE.md](../CLAUDE.md); rancangan pengukuran artifak dan penerimaan game ada di [TEKNIK-DESKTOP.md](TEKNIK-DESKTOP.md).

## Catatan GPU NVIDIA

Pada hardware dengan iGPU aktif, passthrough GPU diskrit ke satu VM adalah konfigurasi utama. Host Check harus menilai fungsi GPU yang relevan serta seluruh anggota IOMMU group sesuai perilaku VFIO, bukan hanya nama perangkatnya:

- Fungsi VGA dan audio HDMI (serta controller tambahan pada slot GPU bila ada) diserahkan ke VM. Perangkat lain di dalam group dapat memerlukan pemeriksaan driver, penataan ulang PCIe, atau penjelasan kepada pengguna; jangan menganggap peringatan tersebut sudah berarti VM siap.
- Fungsi GPU yang saling terkait harus dimodelkan sebagai multifunction dalam satu slot guest bila didukung libvirt/QEMU dan dapat divalidasi. Semua varian group tetap direpresentasikan dalam tes.
- iGPU harus menjadi primary display di BIOS dan monitor utama tersambung ke motherboard. Proses host yang memegang GPU, pemakaian memori grafis, serta reset dan pengembalian device diperiksa sebelum VM start dan sesudah VM stop.
- Mode Looking Glass membutuhkan jalur render dan audio yang didukung versi yang dipilih, termasuk monitor/dummy display bila diperlukan GPU/driver. Ketersediaannya harus dipandu wizard, bukan diserahkan sebagai error sesudah instalasi Windows.
- Resizable BAR dan opsi firmware GPU lain tidak diubah sebagai tweak acak. Jika menjadi hambatan boot/driver pada hardware acuan, catat konfigurasi teruji dan tawarkan perubahan eksplisit dengan jalur pemulihan.

Sasaran profil Desktop Hardware ialah driver resmi dan aplikasi desktop berfungsi pada Windows yang dikonfigurasi secara sah. Setiap hasil kompatibilitas aplikasi pihak ketiga didokumentasikan menurut versi dan kondisi uji, bukan diprediksi dari fitur virtualisasi atau dijadikan janji universal.

## Syarat hardware

- CPU dengan iGPU: Intel tanpa akhiran F/KF, atau AMD Ryzen 7000/9000 non-F atau seri G.
- Virtualisasi (VT-x / AMD-V), IOMMU (VT-d / AMD-Vi), dan Above 4G Decoding aktif di BIOS.
- Motherboard dengan IOMMU group yang rapi, yaitu GPU NVIDIA berada di group sendiri, atau hanya bersama bridge PCIe bawaan platform. Cari laporan pengguna VFIO untuk motherboard tersebut sebelum membeli.
- RAM 32 GB sebaiknya 2×16 GB dual channel, karena performa iGPU bergantung pada bandwidth RAM.

## Hardware acuan

Pengembangan dan pengujian awal difokuskan ke satu mesin: PC pemilik setelah CPU dan GPU-nya diganti pada 21 Desember 2026. Dukungan untuk hardware lain, seperti Intel hybrid dan AMD dua CCD, tetap ada di kode dan diuji dengan data sintetis, tapi belum menjadi prioritas uji di hardware asli. Status pemasangan ada di [PROGRESS.md](PROGRESS.md#hardware-acuan), dan langkah memasang Fedora di samping Windows ada di [PANDUAN-DUALBOOT.md](PANDUAN-DUALBOOT.md).

| Komponen | Hardware | Peran di blueVM |
|---|---|---|
| CPU | AMD Ryzen 5 5500GT (Zen 3 "Cezanne"), 6 core/12 thread, satu CCX dengan L3 16 MB | 5 core untuk VM, 1 core untuk host dan thread emulator QEMU |
| iGPU | Radeon Graphics bawaan 5500GT (PCI `1002:1638`, audio HDMI `1002:1637`), driver `amdgpu` | Layar host, desktop Fedora, dan Looking Glass client |
| GPU untuk VM | NVIDIA GeForce RTX 3070 Ti (`10de:2482`, audio HDMI `10de:228b`) di slot PCIE1 | Diserahkan utuh ke VM Windows 11 lewat VFIO |
| Motherboard | ASRock B550 Pro4, BIOS P4.00 | PCIE1 tersambung ke CPU dan berjalan PCIe 3.0 x16 dengan APU. Port video hanya HDMI 2.1 dan D-Sub |
| RAM | 2×16 GB DDR4-3200 (XMP) | VM 24 GB (default) atau 16 GB (seimbang) |
| Penyimpanan | NVMe 119 GB untuk Fedora, dan NVMe 512 GB dengan satu partisi yang tidak dikenali Fedora (mungkin Windows lama) | Disk VM sekitar 70 GB di SSD Fedora. SSD 512 GB tidak disentuh |
| Monitor | 1920×1080, 144 Hz, ke HDMI motherboard | Shared memory Looking Glass 32 MB |

Konsekuensinya untuk desain dan nilai default:

- **CPU pinning.** Pasangan SMT pada 5500GT kemungkinan besar (0,6), (1,7), sampai (5,11). Perencana tidak bergantung pada perkiraan ini, karena pasangan dibaca dari `siblings` di capabilities libvirt. Dengan strategi default, VM mendapat CPU 1–5 dan 7–11 (`cores='5' threads='2'`), sedangkan host dan `emulatorpin` memakai CPU 0 dan 6. Satu CCX berarti tidak ada CCD yang perlu dipilih.
- **IOMMU group.** Di platform ini GPU di slot CPU biasanya berbagi group dengan "PCIe Dummy Host Bridge" (`1022:1632`) dan "PCIe GPP Bridge" (`1022:1633`). Kedua bridge tetap di host. Yang diserahkan ke VM hanya dua fungsi GPU, misalnya `01:00.0` dan `01:00.1` (nomor bus bisa berbeda). Host Check menganggap susunan ini layak (temuan review HC-4, lihat [Catatan GPU NVIDIA](#catatan-gpu-nvidia)). Susunan group ini diuji dengan `tests/data/testdriver/bluevm-amd.xml`, yang memakai ID produk karangan. Susunan asli PC acuan ada di `tests/data/testdriver/bluevm-b550.xml` dan dinilai siap; Host Check di PC itu juga menilainya siap (22 Desember 2026). IOMMU cukup diaktifkan di BIOS. Tidak perlu parameter kernel, dan `amd_iommu=on` bukan nilai yang valid.
- **iGPU.** iGPU harus tetap hidup walaupun ada kartu grafis (`iGPU Configuration = UMA_AUTO`) dan menjadi adaptor utama (`Primary Video Adaptor = Int Graphics (IGD)`). Memori yang dicadangkan firmware untuk iGPU (UMA) mengurangi RAM host. Di PC acuan `UMA_AUTO` memakai 512 MB (dibaca dari `mem_info_vram_total`, 22 Desember 2026), sehingga host melihat MemTotal 32.201.008 KiB.
- **RAM.** Dengan profil default 24 GB, host kebagian sekitar 7 GB kalau UMA sekitar 512 MB, tapi hanya sekitar 5,5 GB kalau UMA 2 GB (default menurut spesifikasi ASRock). Di bawah 6 GB, perencana memberi peringatan. Kalau host terasa sempit, pakai profil seimbang (16 GB).
- **PCIe 3.0.** APU Cezanne hanya mendukung PCIe 3.0. Untuk kartu sekelas RTX 3070 Ti selisihnya kecil: sekitar 0–2% pada pengukuran RTX 3080.
- **Resizable BAR** dimatikan dulu di BIOS sampai passthrough dasar terbukti stabil.
- **Looking Glass.** Versi stabil B7 butuh monitor atau dummy plug di RTX 3070 Ti. B8 (masih rilis kandidat) memakai Indirect Display Driver dan tidak membutuhkannya. Pemilik memilih B7 dengan kabel DisplayPort dari kartu itu ke monitor yang sama (23 Desember 2026).
- **Penyimpanan.** Berbeda dari rencana di panduan dual boot, Fedora ada di SSD tersendiri berukuran 119 GB, dan disk VM Windows 11 (sekitar 70 GB, keputusan pemilik 23 Desember 2026) ikut di sana. Itu cukup untuk Windows, driver, dan beberapa aplikasi, tetapi tidak untuk game besar. Kedua SSD berada dalam satu IOMMU group dengan perangkat chipset lain, jadi tidak ada yang bisa diserahkan utuh ke VM.
- **Mode AMD RAID.** Windows asli saat ini terpasang dalam mode AMD RAID, yang tidak bisa dipakai installer Fedora. Mode itu harus dimatikan sebelum Fedora dipasang. Caranya ada di panduan dual boot.
- **Secure Boot di host.** Fedora 45 menyala dengan Secure Boot aktif. Modul `kvm`, `kvm_amd`, dan `vfio-pci` sudah bertanda tangan Fedora. Selama host tidak memakai driver NVIDIA, hanya `kvmfr` untuk Looking Glass, yang berada di luar kernel, yang butuh pendaftaran kunci MOK. Tanpa `kvmfr`, Looking Glass memakai shared memory biasa (`ivshmem-plain`, seperti di XML target) yang tidak butuh MOK. Driver NVIDIA di host untuk Fase 6 juga akan butuh MOK.

## Penyimpangan dari ROADMAP

Hasil Fase 1–3 berbeda dari rencana di [ROADMAP.md](ROADMAP.md) pada hal-hal berikut. Sebagian besar berasal dari review adversarial 20 Desember 2026. Penyimpangan Fase 4 ada di [bagian 15 rancangannya](rancangan/FASE4-BLUEVM-HOST.md#15-deviations-from-the-roadmap-text).

- **Penilaian IOMMU group** mengikuti aturan kernel VFIO, bukan aturan "bermasalah bila ada perangkat lain". Rinciannya ada di [Catatan GPU NVIDIA](#catatan-gpu-nvidia) (HC-4).
- **Host Check** punya pemeriksaan tambahan "SPICE for Looking Glass", karena Looking Glass memakai SPICE untuk keyboard, mouse, clipboard, dan audio. Pemeriksaan firmware juga mensyaratkan libvirt 7.2 atau lebih baru, karena profil blueVM memakai `<os><firmware><feature>` yang baru ada sejak versi itu. Host Check juga memeriksa nested virtualization, firmware UEFI dengan Secure Boot, dan TPM 2.0, yang tidak ada di daftar ROADMAP Fase 2.
- **Pembagian CPU** mengikuti domain cache L3, bukan sekadar jumlah CCD. Rinciannya ada di bagian [CPU](#cpu) (TP-1).
- **XML profil** punya sound card ich9 dengan audio SPICE untuk Looking Glass, tidak membuat storage pool, dan memberi peringatan minimum Windows 11. Rinciannya ada di [Konfigurasi VM target](#konfigurasi-vm-target) (PROF-1, PROF-4, PROF-8).
- **UI.** File jendela blueVM bernama `ui/bluevm-window.ui` supaya sesuai pola `ui/bluevm-*.ui`. Jendelanya punya menu File (View Manager, Close, Quit) seperti jendela Connection Details (HC-UI-4, HC-UI-7).
- **Menu blueVM** disisipkan lewat kode Python saat aplikasi berjalan (`virtManager/bluevm/menu.py`), bukan dengan mengedit `ui/manager.ui` seperti di ROADMAP Fase 1, supaya merge dari upstream tetap ringan.

## Kontrak helper host dan akses file host

Bagian ini mencatat perilaku kode Fase 4 yang sudah ada: diimplementasikan dan lulus tes sintetis. Panduan pemakaiannya ada di [BLUEVM-HOST.md](BLUEVM-HOST.md). `check` sudah dijalankan di host acuan pada 23 Desember 2026, sebagai pengguna biasa dan sebagai root; perintah lain belum. Rancangan lengkapnya ada di [rancangan Fase 4](rancangan/FASE4-BLUEVM-HOST.md).

### `bluevm-host`

- `check` hanya membaca. Keluarannya teks, atau JSON dengan `--json` (`"format": 1`). Exit code: 0 semua OK, 4 ada peringatan, 5 ada error. Kode lain di `virtinst/bluevm/hostcli.py` (1–3 dan 6–11) dipakai perintah yang mengubah host.
- `setup-iommu` (`bootargs.py`), `setup-vfio`/`remove-vfio` (`vfio.py`), dan `install-hooks`/`remove-hooks` (`hooks.py`) mengubah host lewat transaksi `txn.py`: cadangan dulu, lalu pemulihan otomatis kalau gagal. `history` menampilkan catatan perubahan dan `rollback` membatalkannya (`txncmd.py`). `hugepages status|alloc|free` (`hugepagecmd.py`) mengatur huge page kernel sampai restart; catatannya adalah ledger yang sama dengan milik hook libvirt (`qemuhook.py`), bukan transaksi. Setiap perintah pengubah menampilkan rencananya lebih dulu dan butuh root.
- Registri di `hostcli.py`: `SUBCOMMANDS` memetakan nama subperintah ke modul dan fungsinya. `CHECK_PROVIDERS` berisi fungsi `(env, conn)` yang mengembalikan daftar `CheckResult`. Isinya 15 cek sesuai urutan bagian 4.2 rancangan: satu dari `txncmd.py`, tujuh dari `setupcheck.py`, satu dari `vfio.py`, empat dari `hooks.py`, dan dua dari `hugepagecmd.py`. Cek hanya membaca host lewat `hostinspect.py`, yang mengembalikan data tanpa saran, dan memberi alasan untuk setiap nilai yang tidak bisa dibaca.
- Keluaran bersifat best effort. Stream `None` (fd tertutup saat exec) diabaikan. Setelah `EPIPE` atau `EIO`, fd stream diarahkan ke `/dev/null`, sehingga flush saat keluar tidak mengubah exit code menjadi 120. `runcli()` mem-flush stdout dan stderr dengan cara yang sama sebelum keluar.
- Teks check dan plan dipecah hanya pada `\n`. Karakter kontrol lain di-escape oleh `printable()`, jadi tidak ada nilai yang bisa memalsukan baris sendiri. Peringatan SEC-17 (kode dijalankan dari folder yang bukan milik root) juga masuk log privileged pada level INFO.
- Koneksi libvirt helper selalu `qemu:///system`. `HostEnv` dan `Runner` di `virtinst/bluevm/hostrun.py` menjalankan prolog root: variabel lingkungan hanya dari daftar izin, semua sinyal direset, dan path alat tetap (`FIXED_ENV`, `TOOL_DIRS`). Selama pengaman tes aktif, root `HostEnv` harus absolut.
- `hostclient.py` adalah klien helper untuk GUI, tanpa GTK. `preview()` membaca rencana sebagai pengguna biasa atau lewat pkexec; `apply()` mengubah host hanya lewat pkexec dan dengan `--expect-plan`, jadi yang dijalankan sama dengan yang dilihat pengguna. Pemakainya halaman Host Check: tombol **Fix...** membuka dialog `virtManager/bluevm/hostsetup.py`, yang menampilkan rencana lengkap sebelum Apply. `GUI_ACTIONS` menentukan perintah mana yang ditawarkan di sana; `setup-vfio` belum, sampai uji hardware H-9 lulus ([bagian 9.3 rancangan Fase 4](rancangan/FASE4-BLUEVM-HOST.md#93-gui-optional-slice-s10)).
- Dari source tree, helper dijalankan dengan `./bluevm-host` di akar repo. Versi terpasang `/usr/bin/bluevm-host` dibuat meson dari `data/bluevm/bluevm-host.in` (shebang `@PYTHON@ -IB`), bersama kebijakan polkit `org.bluevm.host.policy` (9 aksi, `auth_admin`) dan entri tmpfiles `/usr/lib/tmpfiles.d/bluevm.conf`. Ketiganya tercantum di `%files` pada `virt-manager.spec.in`. Paket RPM blueVM bernama sama dengan paket virt-manager dari Fedora, jadi spec-nya memakai `Epoch: 1`; tanpa itu dnf menganggap paket Fedora lebih baru dan menggantikan blueVM. pkexec, polkit, dan entri tmpfiles sudah dicoba di VM Fedora 45 sekali pakai, belum di host acuan.

### `HostFS`

`virtinst/bluevm/hostfs.py` menyediakan akses baca ke file host yang bisa diarahkan ke folder palsu saat tes.

1. `HostFS(root="/", deny=None)` hanya membaca. Kode produksi memakai root `/`; tes memakai folder palsu.
2. Saat dibuat, teks root diperiksa seperti `os.stat()`:
   - `UnicodeEncodeError` atau `ValueError` untuk nama yang tidak bisa di-encode atau berisi byte NUL di mana pun. `UnicodeEncodeError` didahulukan, juga setelah nama yang belum ada. Nama surrogateescape diperlakukan sebagai nama biasa.
   - `FileNotFoundError` untuk teks kosong, dan `OSError` `ENAMETOOLONG` untuk teks 4096 byte atau lebih.
   - Nama yang belum ada diterima sebagai root yang dibuat kemudian, kecuali ada `..` sesudahnya.
3. Root di-resolve sekali seperti kernel: satu nama per langkah, paling banyak 40 symlink, dan `..` setelah link naik dari target link itu. Path tidak pernah keluar dari root yang sudah di-resolve; kalau keluar, muncul `ValueError`. `st_dev` dan `st_ino` root dikunci saat dibuat, atau pada pembacaan pertama yang menemukannya sebagai folder, dan root yang diganti ditolak. Folder di atas root hanya diperiksa lewat root itu. Di luar cakupan: folder di atas root yang belum dikunci, yang diganti menjadi symlink sebelum pembacaan pertama.
4. Pengaman tes: selama `VIRTINST_TEST_SUITE` atau `PYTEST_CURRENT_TEST` diset (`hostfs.tripwire_armed()`), `HostFS` yang mengarah ke root asli (`/`, `//`, `/..`, atau symlink ke `/`) memunculkan `HostAccessForbidden`, turunan `RuntimeError`. `HostFS.leads_to_host_root(root)` menjawab pertanyaan yang sama tanpa membaca apa pun.
5. Metode lunak (`exists`, `isdir`, `read_text`, `listdir`, `readlink_basename`) mengembalikan `False`, nilai default, `[]`, atau `None` saat gagal membaca. Metode ketat (`read_bytes`, `lstat`, `readlink`, `listdir_strict`, `resolve`) memunculkan `OSError`. `resolve()` juga berjalan di root asli, tempat `/..` adalah `/`.
6. `deny` hanya untuk tes dan butuh root palsu. Isinya pasangan (pola, jenis) yang meniru path yang di Fedora hanya bisa dibaca root (`hostrun.ROOT_ONLY_PATHS`): `dir` untuk folder 0700, `file` untuk file 0600, dan `link` untuk `/proc/<pid>/exe` milik user lain. Pembacaan ketat yang ditolak memunculkan `PermissionError` (`EACCES`). Pembacaan lunak yang ditolak memunculkan `RootOnlyRead`, turunan `AssertionError`, karena kode tidak boleh membaca path khusus root secara lunak. `check_access(hostpath, "stat"|"list"|"read")` menerapkan aturan yang sama untuk kode yang membaca tanpa `HostFS`.

### Infrastruktur tes Fase 4

- `tests/bluevm_fakes.py` adalah modul bantu tes, bukan file tes. Isinya:
  - fixture isolasi autouse `bluevm_isolation`, yang di-import setiap modul `tests/test_bluevm_*.py` tanpa mengubah `tests/conftest.py`. Sejak 22 Desember 2026 `test_bluevm_registration_isolation_fixture` menolak modul tes blueVM yang tidak meng-import-nya;
  - host palsu (`make_env`, `SysfsBuilder.reference_host()`, simulator perintah, `FakeClock`, `recover()`) dan daftar pelanggaran harness.
- Aturan host palsu:
  - Root palsu harus absolut, kanonis (`os.path.realpath(root) == root`), dan tidak mengarah ke `/`. `fake_root()` memeriksanya di `make_env()` dan `SysfsBuilder` sebelum membuat atau mengubah apa pun.
  - Guard spawn hanya mengizinkan `sys.executable`, atau file di bawah `tmp_path` yang baris `#!`-nya menjalankan `sys.executable`, dan tidak pernah `shell=True`. `os.system`, `os.exec*`, `os.spawn*`, dan `os.posix_spawn*` ditolak dan dicatat sebagai pelanggaran.
  - `HostAccessRecorder` menolak setiap panggilan (fail closed, pelanggaran `host-access`) dan tidak pernah memanggil fungsi aslinya.
  - Alat palsu `SysfsBuilder.tool()` tidak bisa dijalankan (`FAKE_TOOL_SCRIPT`). `FakeClock` tidak pernah mundur. `SysfsBuilder.write()` bisa menulis ulang file read-only sebagai user biasa.
- Variabel lingkungan di dalam fixture isolasi (sejak 21 Desember 2026, temuan gerbang HERM-1-LOG): `isolated(tmp_path)`, isi fixture `bluevm_isolation`, juga memasang `VIRTINST_TEST_SUITE=1` (nilai yang sama dengan `tests/__init__.py`) dan `XDG_CACHE_HOME=cache_home(tmp_path)` lewat MonkeyPatch yang sama dengan patch lainnya. Keduanya kembali ke keadaan sebelum blok (ada atau tidak ada) saat blok berakhir, termasuk untuk blok bersarang.
  - Alasannya: `tests/test_urls.py` menghapus `VIRTINST_TEST_SUITE` saat di-import, untuk sisa sesi pytest. Tanpa penanda itu, `hostcli.main()` tanpa root (`make_env(euid=1000)`) memanggil `cli.setupLogging()`, yang menulis `bluevm-host.log` ke `$XDG_CACHE_HOME/virt-manager`, secara bawaan `~/.cache/virt-manager` di home asli.
  - `cache_home(tmp_path)` bernilai `<tmp_path>-xdg-cache`, yaitu saudara `tmp_path` di direktori dasar pytest. Direktori ini unik per tes (nama direktori tes pytest tidak pernah memuat `-`) dan berada di luar `tmp_path`, sehingga di luar setiap root palsu `make_env()`/`SysfsBuilder`, root `HostFS`, `tree_snapshot()`, dan pohon yang diizinkan guard spawn. Direktori itu baru ada jika ada kode yang menulis ke sana, jadi tes yang sengaja menghapus `VIRTINST_TEST_SUITE` hanya menulis log di sana, tidak pernah ke home asli. `fake_root()` menolak root di atas `tmp_path` tes yang sedang berjalan, karena folder itu memuat file tes lain dan direktori cache ini.
  - Tes yang memasang atau menghapus salah satu variabel itu dengan `monkeypatch` tetap berlaku, karena `monkeypatch` dipasang sesudah fixture autouse dan dibongkar sebelumnya.
- `tests/bluevm_propcheck.py` adalah plugin pytest untuk gerbang (`-p tests.bluevm_propcheck`). Plugin ini mencetak `bluevm propcheck: N declared, 0 untracked, 0 unseen` dan memuat `KNOWN_UNMAINTAINED`, yang berisi `virtinst/bluevm/artifacts.py` selama keputusan pemilik tentang file itu belum ada.
- Saat menulis tes `HostFS`: jangan jadikan folder di atas root `HostFS` yang sedang dipakai sebagai symlink, buat `HostFS` baru setelah root dibuat ulang, bind socket AF_UNIX dengan nama relatif setelah `chdir`, dan stub `os.lstat` hanya untuk root (`_lstat_root_as`).

## Aturan modifikasi kode

Aturan ini menjaga agar merge dari upstream tetap mudah.

1. **Kode baru masuk ke lokasi milik blueVM sendiri:**

   | Lokasi | Isi |
   |---|---|
   | `virtinst/bluevm/` | Logika inti tanpa GTK: deteksi GPU/IOMMU, perencanaan RAM/CPU, pembuat XML profil, inti provisioning, `diskusers.py` (pencarian pemakai file disk), `wizard.py` (model pembuatan VM), serta helper host `hostcli.py` (CLI `bluevm-host`), `hostrun.py` (`HostEnv`, `Runner`, prolog root), `hostinspect.py` (pembacaan host), `setupcheck.py` (cek kesiapan), `hostwrite.py` (penulisan file host), `txn.py` dan `txncmd.py` (transaksi, `history`, `rollback`), `bootargs.py` (`setup-iommu`), `vfio.py` (`setup-vfio`, `remove-vfio`), `hooks.py` (`install-hooks`, `remove-hooks`), `qemuhook.py` (hook libvirt itu sendiri), `hugepagecmd.py` (`hugepages`), dan `hostclient.py` (klien pkexec untuk GUI). Bisa dites dengan pytest |
   | `virtManager/bluevm/` | UI GTK: Host Check dan dialog **Fix...**, wizard passthrough, dan tab Setup; panel Looking Glass menyusul |
   | `ui/bluevm-*.ui` | File GtkBuilder baru |
   | `data/bluevm/` | Templat `bluevm-host.in`, kebijakan polkit `org.bluevm.host.policy.in`, entri tmpfiles `bluevm.tmpfiles.conf`, dan `meson.build`. Hook libvirt tidak di sini: `install-hooks` menyalinnya dari `qemuhook.py` |
   | `bluevm-host` (akar repo) | Skrip untuk menjalankan helper langsung dari source tree, seperti `./virt-manager` |
   | `tests/test_bluevm_*.py` | Tes unit blueVM |
   | `tests/bluevm_*.py` | Modul bantu tes, bukan file tes: widget GTK pengganti (`bluevm_gtkstub.py`), fixture provisioning (`bluevm_testutil.py`), host palsu Fase 4 (`bluevm_fakes.py`), dan plugin pytest gerbang (`bluevm_propcheck.py`); lihat [kontrak helper host](#kontrak-helper-host-dan-akses-file-host) |
   | `tests/data/testdriver/bluevm-*.xml` | Data uji test driver (iGPU + NVIDIA, kasus IOMMU bagus dan buruk). `bluevm-ref.xml` meniru host acuan untuk `bluevm-host check`, dengan ID NVMe/USB/NIC pengganti (vendor 0xfffe) |
   | `tests/data/bluevm/<jenis>/` | Data uji blueVM: `caps/` (XML capabilities), `compare/` (XML tahap instalasi/final), serta konfigurasi profile dan laporan provisi pengganti; data hardware acuan memakai ID asli |

2. **Perubahan pada file upstream dibatasi pada titik sambung**, misalnya `subdir('bluevm')` di `meson.build`, item menu di `virtManager/manager.py`, atau tombol di `virtManager/createvm.py`. Tandai setiap perubahan dengan komentar `# blueVM:` supaya mudah ditemukan saat merge. Perubahan lain di file upstream hanya kalau tidak ada jalan lain; yang ada sekarang: `virtinst/domcapabilities.py` mencatat XML kemampuan host yang sama hanya sekali di log, karena pemeriksaan blueVM memintanya berulang kali.
3. **Daftarkan setiap file baru di `meson.build`.** Sistem build mendaftarkan file satu per satu, jadi file `.py` atau `.ui` yang tidak didaftarkan tidak akan ikut terpasang.
4. **File `.ui` baru tidak boleh mensyaratkan GTK di atas 3.22.** Aturan ini diperiksa oleh `tests/test_dist.py`.
5. **Rebranding (nama aplikasi, ikon, app ID) ditunda** sampai menjelang rilis, supaya merge di awal tetap ringan.
6. **Perbaikan bug yang juga berlaku di upstream dikirim ke upstream**, supaya beban perawatan fork tidak bertambah.

## Risiko dan mitigasi

| Risiko | Mitigasi |
|---|---|
| Konflik merge dengan upstream makin besar | Ikuti aturan modifikasi kode, dan merge rutin minimal tiap rilis virt-manager |
| IOMMU group motherboard tidak rapi | Cek sebelum membeli, dan Host Check memberi peringatan yang jelas. ACS override hanya opsi lanjutan karena melemahkan isolasi keamanan |
| GPU NVIDIA dipegang driver atau proses host saat VM start | Kartu diikat ke `vfio-pci` sejak boot (D-01), jadi host tidak pernah memuat driver grafis untuknya. `bluevm-host check` memastikan ikatan itu aktif, dan hook menolak start yang akan mengambil GPU yang masih dipakai host. Tanpa ikatan itu libvirt menolak start (`managed='no'`); jangan melepas kartu secara manual dengan `virsh nodedev-detach` saat desktop berjalan |
| Alokasi hugepages gagal karena fragmentasi | Kompaksi memori lalu coba lagi, atau tawarkan mode terjamin |
| Perubahan perilaku driver NVIDIA | Uji di beberapa versi driver dan catat versi yang didukung |
| GTK3 makin usang | Ikuti port upstream bila ada; logika inti dipisahkan dari UI di `virtinst/bluevm/` |
