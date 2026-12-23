# Lampiran panduan bluevm-host

Lampiran ini melengkapi [Menyiapkan Fedora untuk VM Windows](BLUEVM-HOST.md). Anda hanya membukanya kalau panduan itu atau Claude memintanya.

## Angka hasil perintah

Setiap perintah `bluevm-host` berakhir dengan satu angka. `echo $?`, tepat sesudah perintahnya, menampilkannya.

| Angka | Artinya |
|---|---|
| 0 | Berhasil, atau tidak ada yang perlu diubah |
| 1 | Berhenti karena error yang tidak terduga, atau karena **Ctrl+C** sebelum pertanyaannya dijawab |
| 2 | Perintahnya salah ketik |
| 3 | Anda tidak menjawab `y` |
| 4 | `check` menemukan peringatan |
| 5 | `check` menemukan error |
| 6 | Gagal atau dihentikan, dan keadaan sebelumnya sudah dipulihkan |
| 7 | Pemulihannya belum lengkap |
| 8 | Ditolak, tidak ada yang berubah |
| 9 | Kata `sudo` belum ditulis |
| 10 | Keadaan PC berubah sejak daftarnya ditampilkan |
| 11 | `bluevm-host` lain masih bekerja |

## Menutup catatan perubahan yang terputus

Pakai ini hanya kalau perubahan yang terputus sudah diperbaiki dengan cara lain, tetapi `rollback` tetap ditolak. Perintah ini hanya menutup catatannya, supaya perubahan lain bisa jalan lagi. **Tidak ada yang dibatalkan.** Ambil `TXID` dari `sudo bluevm-host history`.

```bash
sudo bluevm-host rollback TXID --abandon
```

Berhasil kalau muncul **is abandoned** (sudah ditutup). Kalau yang terputus adalah `setup-vfio`, jalankan `sudo bluevm-host remove-vfio` sesudahnya.

## PC tanpa entri rescue

Kalau PC tidak punya entri rescue tetapi punya dua kernel atau lebih, `setup-vfio` membiarkan file boot satu kernel lama tanpa perubahan. Kernel itu menjadi jalan kembalinya; daftar perubahan menyebut versinya. Ini hanya berlaku sampai Fedora menghapus kernel itu saat pembaruan.

## setup-iommu

**PC Anda (AMD, RTX 3070 Ti) tidak membutuhkan perintah ini.** Jawabannya hanya **Nothing to do.** (tidak ada yang perlu dilakukan).

VM membutuhkan IOMMU, fitur prosesor yang memisahkan perangkat milik VM dari Fedora. Di PC AMD fitur itu dinyalakan dari BIOS. Di PC Intel, dan di PC yang IOMMU-nya dimatikan lewat pengaturan boot, perintah ini menyalakannya. Sesudahnya PC perlu di-restart.

```bash
sudo bluevm-host setup-iommu
```

Untuk membatalkannya, ambil nomor perubahannya dari `sudo bluevm-host history`, jalankan perintah ini dengan nomor itu, lalu restart PC. Batalkan juga sebelum blueVM dicopot.

```bash
sudo bluevm-host rollback TXID
```

### Membatalkan setup-iommu secara manual

Pakai bagian ini hanya kalau `setup-iommu` pernah mengubah sesuatu, dan `bluevm-host` sudah tidak ada atau selalu gagal. **Di PC Anda jangan jalankan perintah di tabel ini:** sebagian di antaranya mematikan IOMMU, dan VM tidak bisa menyala lagi.

Selama `bluevm-host` masih ada, `sudo bluevm-host history TXID` menampilkan perintah yang tepat di baris **Undo by hand:** (membatalkan secara manual). Tanpa itu, cari di tabel ini apa yang dulu ditambah (**Added:**) dan apa yang dihapus atau diganti (**Removed:**, **Replaced:**).

| Ditambah | Dihapus atau diganti | Perintah untuk membatalkannya |
|---|---|---|
| – | `amd_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --args="amd_iommu=off"` |
| – | `iommu=off` | `cd / && sudo grubby --update-kernel=ALL --args="iommu=off"` |
| – | `amd_iommu=off iommu=off` | `cd / && sudo grubby --update-kernel=ALL --args="amd_iommu=off iommu=off"` |
| `iommu=pt` | – | `cd / && sudo grubby --update-kernel=ALL --remove-args="iommu=pt"` |
| `iommu=pt` | `amd_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="amd_iommu=off"` |
| `iommu=pt` | `iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="iommu=off"` |
| `iommu=pt` | `amd_iommu=off iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="iommu=pt" --args="amd_iommu=off iommu=off"` |
| `intel_iommu=on` | – | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on"` |
| `intel_iommu=on` | `iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="iommu=off"` |
| `intel_iommu=on` | `intel_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="intel_iommu=off"` |
| `intel_iommu=on` | `iommu=off intel_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on" --args="iommu=off intel_iommu=off"` |
| `intel_iommu=on,igfx_off` | `intel_iommu=igfx_off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off" --args="intel_iommu=igfx_off"` |
| `intel_iommu=on,igfx_off` | `iommu=off intel_iommu=igfx_off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off" --args="iommu=off intel_iommu=igfx_off"` |
| `intel_iommu=on iommu=pt` | – | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt"` |
| `intel_iommu=on iommu=pt` | `iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="iommu=off"` |
| `intel_iommu=on iommu=pt` | `intel_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="intel_iommu=off"` |
| `intel_iommu=on iommu=pt` | `iommu=off intel_iommu=off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on iommu=pt" --args="iommu=off intel_iommu=off"` |
| `intel_iommu=on,igfx_off iommu=pt` | `intel_iommu=igfx_off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off iommu=pt" --args="intel_iommu=igfx_off"` |
| `intel_iommu=on,igfx_off iommu=pt` | `iommu=off intel_iommu=igfx_off` | `cd / && sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on,igfx_off iommu=pt" --args="iommu=off intel_iommu=igfx_off"` |

Kalau file `/etc/kernel/cmdline` belum ada sebelum `setup-iommu` dijalankan, hapus juga file itu. Kalau dulu sudah ada, seperti di PC Anda, atau Anda tidak yakin, jangan dihapus.

```bash
sudo rm -f /etc/kernel/cmdline
```

Terakhir, jalankan ini dan restart PC. Kalau `/etc/kernel/cmdline` baru saja Anda hapus, jalankan `sudo restorecon /etc/default/grub` saja:

```bash
sudo restorecon /etc/default/grub /etc/kernel/cmdline
```
