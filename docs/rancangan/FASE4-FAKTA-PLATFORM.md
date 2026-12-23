> **Catatan untuk pembaca (21 Desember 2026, diperbarui 22 Desember 2026).** Ini kumpulan fakta platform (kernel, libvirt, Fedora, polkit, SELinux) yang dipakai [rancangan Fase 4](FASE4-BLUEVM-HOST.md). Fakta dikumpulkan dari sumber primer pada 20 Desember 2026 dan ditulis dalam bahasa Inggris. Tingkat keyakinan tiap fakta tertulis di sampingnya. Pada 22 Desember 2026 fakta-fakta ini dibandingkan dengan alat Fedora 45 yang asli, di container dan VM kecil; hasilnya ada di bagian 9. Di PC acuan baru berkas yang bisa dibaca pengguna biasa yang dilihat. Pemeriksaan yang butuh root, restart, atau kartu RTX masih menunggu checklist di PC itu.

# Phase 4 platform facts (bluevm-host, polkit, libvirt hook, hugepages)

Collected 2026-12-20 from primary sources (kernel docs/source, libvirt docs/source, Fedora/CentOS
Stream dist-git, dracut-ng, polkit, systemd, selinux-policy, man7). Confidence: **high** = official or
primary source (or two independent reliable ones); **medium** = one secondary source, a source for a
sibling distro (CentOS Stream for Fedora), or an inference from primary sources; **low** = unverified.

Access notes: docs.fedoraproject.org, src.fedoraproject.org, forge.fedoraproject.org, wiki.archlinux.org
and docs.redhat.com blocked automated fetching (Anubis/403). Fedora dist-git content was therefore taken
from the CentOS Stream c10s mirrors on gitlab.com (same packaging lineage), and Fedora 45 package
versions from packages.fedoraproject.org.

On 22 Dec 2026 the facts were compared with the real tools of Fedora 45 in containers and small VMs, and with
the files of the reference PC that a normal user can read. Section 9 says what ran where. Marks:
**checked on Fedora 45, 22 Dec 2026** means that the real tool or its installed source shows it;
**corrected 22 Dec 2026** means that the earlier text was wrong or incomplete and was replaced here. A fact
without a mark still rests on its sources alone. Nothing ran as root on the reference PC, so no mark means
"verified on hardware".

Fedora 45 versions (packages.fedoraproject.org, high): kernel 7.2.11-300.fc45 (GA), libvirt 12.6.0-2.fc45,
qemu-system-x86-core 11.1.2-1.fc45, virt-install 5.1.0-5.fc45, grubby 8.40-91.fc45 (/usr/bin/grubby),
driverctl 0.121-3.fc45, gnome-boxes 50.0-8.fc45, sdubby 1.0-15.fc45. The reference PC has the same versions
(`rpm -q`, 22 Dec 2026); driverctl, sdubby and virt-install are not installed there.

---------------------------------------------------------------------------------------------------

## 1. Kernel IOMMU parameters and detection

**F1.1 `amd_iommu=` has no `on` value; AMD-Vi is enabled by default.** (high)
- kernel-parameters lists only: `fullflush` (deprecated, = iommu.strict=1), `off`, `force_isolation`,
  `force_enable`, `pgtbl_v1` (default), `pgtbl_v2`, `irtcachedis`, `nohugepages`, `v2_pgsizes_only`.
- `parse_amd_iommu_options()` logs unknown tokens with `pr_notice("Unknown option - '%s'\n")`, prefix
  `AMD-Vi: `, and skips them. So `amd_iommu=on` only produces `AMD-Vi: Unknown option - 'on'`.
- `static bool amd_iommu_disabled __initdata;` starts false; init bails out only on
  `if (no_iommu || amd_iommu_disabled)`. So the AMD IOMMU is used whenever firmware exposes it (IVRS),
  unless `amd_iommu=off` or `iommu=off`.
- Sources: https://www.kernel.org/doc/html/latest/admin-guide/kernel-parameters.html ,
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/amd/init.c
- Design: on AMD, `setup-iommu` needs no kernel argument. Never add `amd_iommu=on`. If it is already
  present, `check` can report it as a harmless no-op and offer to remove it.

**F1.2 libvirt's `virt-host-validate` gives a misleading AMD hint.** (high)
- `virHostValidateIOMMU()` takes the vendor from /proc/cpuinfo (vmx/svm). It checks
  `/sys/firmware/acpi/tables/DMAR` (Intel) or `.../IVRS` (AMD). It treats IOMMU as enabled when
  `stat("/sys/kernel/iommu_groups").st_nlink > 2`. For AMD it prints
  "Add iommu=pt iommu=1 to kernel cmdline arguments", but `iommu=1` is not a documented iommu= value.
- Source: https://gitlab.com/libvirt/libvirt/-/raw/master/tools/virt-host-validate-common.c
- Design: do not copy this hint. Reuse the detection method (ACPI table plus iommu_groups).

**F1.3 What `iommu=pt` means: it only affects host-owned devices and is not needed for VFIO.** (semantics high; "not needed" medium)
(kernel config checked on Fedora 45, 22 Dec 2026)
- `iommu=pt` is "Use passthrough mode by default (Equivalent to iommu.passthrough=1)".
- When unset, `iommu.passthrough` falls back to CONFIG_IOMMU_DEFAULT_PASSTHROUGH. The Kconfig help says
  passthrough devices "are identity-mapped, giving them unrestricted access to memory".
- The Kconfig choice "IOMMU default domain type" defaults to `IOMMU_DEFAULT_DMA_LAZY if X86`
  (translated, lazy flush). Fedora/ark sets `# CONFIG_IOMMU_DEFAULT_PASSTHROUGH is not set`.
- Proxmox describes `iommu=pt` as optional: "enabling this mode might increase performance".
- VFIO-assigned devices get their own domain, so passthrough mode only changes the host's DMA-API
  devices. That last point is inferred and medium confidence.
- Checked: kernel-core-7.2.11-300.fc45 has `CONFIG_IOMMU_DEFAULT_DMA_LAZY=y` and
  `# CONFIG_IOMMU_DEFAULT_PASSTHROUGH is not set` (/lib/modules/7.2.11-300.fc45.x86_64/config).
- Sources: kernel-parameters (above), https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/Kconfig ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_IOMMU_DEFAULT_PASSTHROUGH ,
  https://pve.proxmox.com/wiki/PCI(e)_Passthrough
- Design: do not add `iommu=pt` by default. If it is offered, state the trade-off: some host DMA
  performance against weaker DMA isolation for host devices.

**F1.4 The default-domain type of each group is visible at runtime.** (high) (checked on Fedora 45, 22 Dec 2026)
- `/sys/kernel/iommu_groups/<grp>/type` exists since v5.11. It shows `DMA`, `DMA-FQ` (lazy), `identity`
  (passthrough) or `auto`. Writing it is only allowed when the group's devices are unbound.
- Checked on the reference PC (kernel 7.2.11, no IOMMU argument on /proc/cmdline; the files are world-readable):
  four of the five groups are `DMA-FQ`, and the group of the iGPU is `identity`. The likely reason: the AMD
  driver asks for `identity` by itself when a device supports PASIDs and memory encryption is off
  (`amd_iommu_def_domain_type()`, drivers/iommu/amd/iommu.c v7.2.11 lines 3125-3151).
- Sources: https://raw.githubusercontent.com/torvalds/linux/master/Documentation/ABI/testing/sysfs-kernel-iommu_groups ,
  https://raw.githubusercontent.com/gregkh/linux/v7.2.11/drivers/iommu/amd/iommu.c
- Design (corrected 22 Dec 2026): `check` can report the type of each group. One `identity` group does not show
  that iommu=pt is in effect; on AMD expect `DMA-FQ` for most groups and `identity` for the iGPU's.

**F1.5 Intel: upstream enables VT-d by default, Fedora does not.** (high)
(kernel config checked on Fedora 45, 22 Dec 2026)
- Upstream `INTEL_IOMMU_DEFAULT_ON` has `default y`.
- Fedora/RHEL kernel-ark (os-build, used to generate Fedora configs) has
  `# CONFIG_INTEL_IOMMU_DEFAULT_ON is not set` in redhat/configs/common/generic/x86. There is no Fedora
  override, and the file has existed since the 2019 import. Fedora already disabled Intel IOMMU by
  default in kernel-3.1.5-7 (2011).
- Proxmox (Ubuntu-based kernel) says "With recent kernels (6.8 or newer), this is also true for Intel CPUs".
  That does not hold for Fedora.
- Checked: kernel-core-7.2.11-300.fc45 has `# CONFIG_INTEL_IOMMU_DEFAULT_ON is not set`.
- Sources: https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/intel/Kconfig ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/x86/CONFIG_INTEL_IOMMU_DEFAULT_ON ,
  https://gitlab.com/api/v4/projects/cki-project%2Fkernel-ark/repository/commits?path=redhat/configs/common/generic/x86/CONFIG_INTEL_IOMMU_DEFAULT_ON&ref_name=os-build ,
  https://lists.fedoraproject.org/pipermail/kernel/2011-December/003541.html , https://pve.proxmox.com/wiki/PCI(e)_Passthrough
- Design: on Fedora Intel hosts, `setup-iommu` adds `intel_iommu=on` when the DMAR table is present and
  iommu_groups is empty. Decide from runtime state, never from assumed distro defaults.

**F1.6 IOMMU state can be read without dmesg.** (high) (AMD part checked on Fedora 45, 22 Dec 2026)
- `/sys/kernel/iommu_groups/` holds one subdirectory per group (ABI since v3.5). An empty directory means
  no IOMMU is active.
- `/sys/class/iommu/<iommu>/` is registered by the driver: AMD uses the name `ivhd%d`
  (iommu_device_sysfs_add in amd/init.c), Intel uses `dmar%d` (intel/dmar.c).
- `/sys/bus/pci/devices/<bdf>/iommu` and `.../iommu_group` are symlinks.
- If `/sys/firmware/acpi/tables/IVRS` (AMD) or `DMAR` (Intel) is missing, the firmware does not expose an
  IOMMU (off in BIOS or unsupported). This is the same test virt-host-validate uses.
- `/proc/cmdline` holds the current arguments and is world-readable.
- Checked on the reference PC as a normal user: /sys/class/iommu holds `ivhd0`, /sys/kernel/iommu_groups holds
  five groups, and /sys/firmware/acpi/tables lists `IVRS`, whose file is 0400.
- Sources: sysfs-kernel-iommu_groups (above),
  https://raw.githubusercontent.com/torvalds/linux/master/Documentation/ABI/testing/sysfs-class-iommu ,
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/amd/init.c ,
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/intel/dmar.c , virt-host-validate (F1.2)
- Design: hostcheck already counts iommu_groups. Adding the IVRS/DMAR existence test separates
  "enable it in BIOS" from "needs a kernel argument". Existence tests on the ACPI table directory work
  unprivileged; the table files themselves are root-only.

**F1.7 Unprivileged dmesg is blocked on Fedora.** (high) (checked on Fedora 45, 22 Dec 2026)
- kernel-ark has `CONFIG_SECURITY_DMESG_RESTRICT=y` since commit a595538c (2024-02-07, "Turn on
  SECURITY_DMESG_RESTRICT"). This sets kernel.dmesg_restrict=1 by default; it can be changed at runtime.
- systemd tmpfiles grants `group:wheel:r-x` and `group:adm:r-x` ACLs on the journal directories, so admin
  users can run `journalctl -k` without root.
- Checked on the reference PC: `CONFIG_SECURITY_DMESG_RESTRICT=y`, /proc/sys/kernel/dmesg_restrict is 1, and
  /usr/lib/tmpfiles.d/systemd.conf:26-34 (systemd-262-3.fc45) sets the ACLs. journalctl itself was not run.
- Sources: https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_SECURITY_DMESG_RESTRICT ,
  https://gitlab.com/api/v4/projects/cki-project%2Fkernel-ark/repository/commits?path=redhat/configs/common/generic/CONFIG_SECURITY_DMESG_RESTRICT&ref_name=os-build ,
  https://raw.githubusercontent.com/systemd/systemd/main/tmpfiles.d/systemd.conf.in
- Design: the GUI Host Check must not depend on dmesg. `bluevm-host check`, running as root, may read
  the kernel log for extra hints such as "AMD-Vi: Unknown option".

**F1.8 BIOS setting caveat.** (medium)
- Proxmox: "IOMMU or VT-d: Set to 'Enabled' or equivalent, often 'Auto' is not the same."
- On the reference PC (ASRock B550 Pro4, BIOS P4.00) the IVRS table and the groups appeared on 22 Dec 2026 only
  after the owner chose "Enabled". The earlier value was not recorded, so "Auto" itself is still untested.
- Source: https://pve.proxmox.com/wiki/PCI_Passthrough
- Design: guidance text for the ASRock "IOMMU" option. The IVRS check in F1.6 detects the outcome.

## 2. Fedora 45 kernel command line management

**F2.1 What `grubby --update-kernel=ALL --args/--remove-args` changes.** (high; corrected 22 Dec 2026)
- Fedora's grubby is the grubby-bls shell script installed as /usr/bin/grubby (grubby-8.40-91.fc45).
- For each matched BLS entry, the rescue entry included, it rewrites the `options` line. With the target `ALL`
  it skips entries whose options use `$kernelopts` (those take their arguments from grubenv); a call for one
  entry changes such an entry too.
- When the target is `ALL` and args were given, it also:
  - rewrites `GRUB_CMDLINE_LINUX` in /etc/default/grub, only on grub2, only without `--no-etc-grub-update`, and
    only if the file exists and the value is not empty (F9.2);
  - updates `kernelopts` in grubenv, but only if it was already set;
  - updates /etc/kernel/cmdline. If that file is missing it is first seeded from the args of the LAST entry
    that `--info=ALL` lists: the rescue entry, or the oldest kernel when there is no rescue entry. The comment
    in the script says "the most recent one", but the code takes index -1. Of an existing file only the first
    line survives. An existing file is never seeded, not even an empty one: that then holds the new argument
    alone, without `root=`, and the next kernel takes its arguments from it (F2.3).
- A call for one kernel changes only the entries of that kernel. It leaves /etc/default/grub and
  /etc/kernel/cmdline alone and seeds nothing.
- Checked: /usr/bin/grubby lines 499-517, 525 and 535-547; `grubby/out/grubby/10`, `30`, `40` to `43`, `50` to
  `52`, `54`, `55`, `61` and `62`; `grubby/out/kernel-install-vm/B2`; `review/out/s4/minor/empty-cmdline.txt`. The
  earlier text said that the file is seeded from the newest entry, and it did not know the case of the empty value.
- Changelog (shared Fedora/CentOS history): "Make grubby to also update GRUB_CMDLINE_LINUX in
  /etc/default/grub" (8.40-41, 2020); "Additionally write to /etc/kernel/cmdline" and "Handle updating
  /etc/kernel/cmdline" (8.40-60/-64, 2022). Fedora 45 ships the later 8.40-91.
- Sources: https://gitlab.com/redhat/centos-stream/rpms/grubby/-/raw/c10s/grubby-bls ,
  https://gitlab.com/redhat/centos-stream/rpms/grubby/-/raw/c10s/grubby.spec ,
  https://packages.fedoraproject.org/pkgs/grubby/grubby/fedora-45.html , https://fedoraproject.org/wiki/GRUB_2
- Design: use grubby with `--update-kernel=ALL` and do not edit these files directly. Back up all three
  artefacts: the BLS options of every entry, /etc/kernel/cmdline, and GRUB_CMDLINE_LINUX.

**F2.2 `update_args()` semantics: `--args` silently replaces an existing value.** (high) (checked on Fedora 45, 22 Dec 2026)
- Removing a bare key removes every occurrence, whether written as `key` or `key=value`.
- Removing `key=value` removes only the first exact match.
- Adding `key=value` first removes all existing occurrences of that key, then appends the new argument at
  the end. Removal runs before addition.
- `--remove-args` takes one match away each time it names a `key=value`. So naming it as often as the place with the
  most copies has it clears every entry, /etc/kernel/cmdline and GRUB_CMDLINE_LINUX in one call; the places with fewer
  copies lose nothing else.
- Details that the real tool showed: of equal bare keys that stand next to each other some stay
  (`quiet quiet quiet rhgb quiet` becomes `quiet rhgb`); an argument works as a sed pattern, so a dot matches any
  character; removing `iommu` does not touch `intel_iommu=...`.
- Checked: /usr/bin/grubby lines 460-485; `grubby/out/grubby/14` to `26` and `e3`; `facts/out/grubby.remove`.
- Source: grubby-bls (F2.1)
- Design: before adding an argument, detect whether the key already exists with a different value. Record
  the old value so rollback can restore it. Rollback is "remove what we added and re-add what we
  replaced", not just remove.

**F2.3 Where a newly installed kernel gets its command line.** (high) (checked on Fedora 45, 22 Dec 2026)
- The kernel-install plugin 20-grub.install builds the new entry's options from:
  1. /etc/kernel/cmdline, if present;
  2. else /usr/lib/kernel/cmdline;
  3. else /proc/cmdline, minus `BOOT_IMAGE=`/`initrd=`.
- It runs `grub2-mkconfig -o /etc/grub2.cfg` if /etc/kernel/cmdline is older than /etc/default/grub
  (`-ot` test).
- The entry is written to /boot/loader/entries/<machine-id>-<kver>.conf. The directory is created with
  `mkdir -m 0700 -p` if missing.
- grub2 2.06-46: "Populate /etc/kernel/cmdline during mkconfig". kernel-install itself never creates that file.
- Checked: /usr/lib/kernel/install.d/20-grub.install lines 108-129 (grub2-common-2.12-81.fc45); in a VM
  `grubby/out/kernel-install-vm/A1`, `A4`, `B1`, `B3`, `C0` and `C1`. The grub2-mkconfig run of the `-ot` case
  rewrites every existing entry too (F2.4). The entry files are 0644 inside the 0700 directory. Source 2,
  /usr/lib/kernel/cmdline, was only read in the script.
- Sources: https://gitlab.com/redhat/centos-stream/rpms/grub2/-/raw/c10s/20-grub.install ,
  https://gitlab.com/redhat/centos-stream/rpms/grub2/-/raw/c10s/grub2.spec
- Design: a kernel installed between apply and rollback inherits the blueVM arguments. Roll back with
  `--update-kernel=ALL` plus /etc/kernel/cmdline, not by restoring old entry files. Also, writing
  /etc/default/grub after /etc/kernel/cmdline would trigger a grub2-mkconfig on the next kernel install;
  grubby writes them in the safe order.

**F2.4 `grub2-mkconfig` is not needed after grubby, and it rewrites every entry.** (high; corrected 22 Dec 2026)
- grubby has already changed the entries, so grub2-mkconfig has nothing to add.
- On Fedora 45 grub2-mkconfig rewrites the `options` of EVERY entry, the rescue entry included: `root=` plus
  GRUB_CMDLINE_LINUX plus GRUB_CMDLINE_LINUX_DEFAULT. It drops `$tuned_params` (F9.3). The option
  `--update-bls-cmdline` does not exist here (exit 1); `--no-grubenv-update` is the one that leaves the entries
  alone. The earlier text said the opposite, from a CentOS Stream patch and the RHEL 10 docs.
- On F34+ UEFI, /boot/efi/EFI/fedora/grub.cfg "is a small stub file that merely forwards to
  /boot/grub2/grub.cfg"; the Fedora wiki says "Refrain from using grub2-mkconfig -o /boot/efi/EFI/fedora/grub.cfg".
  The tool refuses to overwrite that stub.
- Checked (grub2-tools-2.12-81.fc45): /etc/grub.d/10_linux lines 161-186 and 273-275, read in a container because
  the directory is root-only on the reference PC; /usr/bin/grub2-mkconfig lines 100-118;
  `grubby/out/kernel-install-vm/A6`, `D1` to `D3` and `F3`; `grubby/out/grub-boot/18` and `19`.
- Sources: https://git.almalinux.org/rpms/grub2/src/branch/c9s/0327-grub-mkconfig-dont-overwrite-BLS-cmdline-if-BLSCFG.patch ,
  https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10/html/managing_monitoring_and_updating_the_kernel/configuring-kernel-command-line-parameters ,
  https://fedoraproject.org/wiki/GRUB_2
- Design: bluevm-host never runs grub2-mkconfig. It would also give the rescue entry the new arguments.

**F2.5 Reading back the current and next-boot command line.** (high) (checked on Fedora 45, 22 Dec 2026)
- Current boot: /proc/cmdline.
- Next boot: `grubby --info=DEFAULT` (or `--info=ALL`, `--info=<index|/boot/vmlinuz-...|TITLE=...>`) and
  `grubby --default-kernel` / `--default-index`.
- `--info` output keys: `index=N`, `kernel="..."`, `args="..."`, `root="..."` (only if root= is present),
  `initrd="..."`, `title="..."`, `id="..."`. `root=` is taken out of `args`, and `initrd` can hold
  `$tuned_initrd`.
- BLS entries live in a directory that 20-grub.install creates with mode 0700, so reading them needs root.
- As a normal user the exit status misleads: `--info=ALL` and even an `ALL` update exit 0 with nothing on stdout,
  `--default-index` prints an empty line and `--default-kernel` prints `/boot`, both with exit 0. Only stderr has
  the reason (`Permission denied` lines). Only a call that names a kernel exits 1 (`The param ... is incorrect`).
- As root `--info=ALL` and `--default-index` exit 0 as well, whatever they find: without any entry file the first prints
  nothing and the second an empty line.
- For an entry with `$kernelopts`, `--info` prints the value of that variable if grubenv sets it, else its name as
  written.
- Checked: /usr/bin/grubby lines 141-157 and 247-284; `grubby/out/grubby/01`, `05`, `60`, `63`, `88` and `a0` to `a4`;
  `facts/out/grubby.empty-boot`. On the reference PC /boot/loader/entries is 0700 root and /etc/kernel/cmdline is 0644.
- Sources: grubby-bls (F2.1), 20-grub.install (F2.3)
- Design: the unprivileged GUI can show /proc/cmdline and /etc/kernel/cmdline (normally 0644). It should
  get the pending next-boot state from `bluevm-host check` (root) or from blueVM's own state file. Parse
  `key="value"` lines.

**F2.6 Fedora Atomic / ostree systems need a different tool.** (medium)
- Detect them by the existence of /run/ostree-booted. ostree has created this file since 2014 (GNOME bug
  725380), and bootc and ostree-ext use it for detection.
- Kernel arguments are changed with `rpm-ostree kargs --append=K=V` / `--delete=` / `--replace=` /
  `--append-if-missing=` / `--delete-if-present=`. Changes "are applied to a new deployment and a reboot
  is necessary". `rpm-ostree rollback` swaps the default deployment.
- `--append-if-missing` mishandles several arguments passed in one string (COS-2701).
- grub2 changelog: "Handle ostree's non-writable /etc/kernel".
- Sources: https://bugzilla.gnome.org/show_bug.cgi?id=725380 ,
  https://lists.fedoraproject.org/archives/list/kexec@lists.fedoraproject.org/thread/E72BIU7NITNMY643GOD2Q7L33SKK32IB/ ,
  https://github.com/bootc-dev/bootc/pull/1661 , https://docs.fedoraproject.org/en-US/fedora-coreos/kernel-args/ ,
  https://man.docs.euro-linux.com/EL%208/rpm-ostree/rpm-ostree.1.en.html , https://issues.redhat.com/browse/COS-2701 ,
  https://coreos.github.io/rpm-ostree/administrator-handbook/
- Design: on ostree systems, refuse with a clear message (or add a separate rpm-ostree backend later).
  Never run grubby, dracut, or /etc writes for boot configuration there.

**F2.7 systemd-boot systems may have a different `grubby`.** (high) (checked on Fedora 45, 22 Dec 2026)
- Fedora 45 ships sdubby, which installs its own /usr/bin/grubby plus updateloaderentries,
  /boot/efi/loader/loader.conf and /etc/kernel/install.conf.
- Checked: sdubby-1.0-15.fc45 was unpacked in a container, not run. It conflicts with grubby. Its install.conf
  holds only `BOOT_ROOT=/boot/efi` and no `layout=` line, so the package that owns /usr/bin/grubby tells the two
  apart and `layout=` does not. On the reference PC the owner is grubby.
- Source: https://packages.fedoraproject.org/pkgs/sdubby/sdubby/fedora-45.html
- Design: confirm grub2+BLS (for example `rpm -qf /usr/bin/grubby` = grubby) before acting; refuse
  other bootloaders at first.

**F2.8 /usr/sbin is merged into /usr/bin since Fedora 42.** (high) (checked on Fedora 45, 22 Dec 2026)
- "/usr/sbin directory becomes a symlink to bin"; old paths keep working; the default PATH holds /usr/bin.
- Checked: /usr/sbin is a link to `bin` on the reference PC (filesystem-3.18-59.fc45).
- Source: https://fedoraproject.org/wiki/Changes/Unify_bin_and_sbin
- Design: call tools by absolute /usr/bin paths, or resolve them with a fixed PATH.

## 3. VFIO binding options for a GPU dedicated to the VM

**F3.1 libvirt `managed='yes'`.** (high) (`managed='no'` checked on Fedora 45, 22 Dec 2026)
- "when managed is 'yes' it is detached from the host before being passed on to the guest and
  reattached to the host after the guest exits". With `managed='no'` the user must call
  virNodeDeviceDetachFlags (`virsh nodedev-detach`) before start and reattach after.
- libvirt loads the stub module itself (`virKModLoad`), writes `driver_override`, then unbinds the
  current driver through `driver/unbind` (virpci.c).
- Checked with libvirt 12.6.0-2.fc45: a start with an unmanaged PCI `hostdev` that a host driver holds is refused,
  and the driver stays (F9.19). An `nvme` disk is the exception: libvirt takes its controller from the host driver
  even with `managed='no'` (F9.20). `managed='yes'` was not tried on any real device.
- Sources: https://libvirt.org/formatdomain.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virpci.c
- Design: the ARSITEKTUR flow needs no host configuration for binding. The risk is runtime unbinding from
  nouveau (F3.3).

**F3.2 Early-binding mechanisms.** (high) (b and c checked on Fedora 45, 22 Dec 2026)
- (a) Kernel argument `vfio-pci.ids=VID:DID,...`. "modprobe looks through the kernel command line
  (/proc/cmdline) and collects module parameters when it loads a module". Fedora builds
  CONFIG_VFIO=m and CONFIG_VFIO_PCI=m, so this only works if vfio-pci loads before nouveau.
- (b) /etc/modprobe.d: `options vfio-pci ids=...` plus `softdep nouveau pre: vfio-pci`. softdep
  declares "soft, or optional, module dependencies"; the `pre:` modules load first.
- (c) dracut: `force_drivers+=" vfio-pci "` adds the module to the initramfs and "it is ensured that the
  drivers are tried to be loaded early via modprobe". dracut.sh writes `rd.driver.pre=<mod>` into
  /etc/cmdline.d/20-force_drivers.conf inside the image. `rd.driver.pre=` means "force loading kernel
  module" and needs the module in the image. Hostonly is the dracut default, and 80base copies
  /etc/modprobe.d/*.conf into hostonly images. So changes to modprobe.d or dracut.conf.d need
  `dracut -f --kver <v>` or `dracut -f --regenerate-all`.
- (d) driverctl: `driverctl set-override <bdf> vfio-pci` is persistent in /etc/driverctl.d and applied by
  udev (05-driverctl.rules, driverctl@.service). It "can also change already assigned drivers, assuming
  they are not in use by the system". The F45 package ships no dracut module.
- Checked for (b) and (c) with dracut-111-4.fc45 and kernel 7.2.11: 20-force_drivers.conf in the image holds
  exactly `rd.driver.pre=vfio_pci` and a newline (23 bytes), because dracut turns every `-` into `_`; hostonly is
  the default and the image holds /etc/modprobe.d/*.conf; with the softdep line vfio-pci is loaded before nouveau.
  VFIO, VFIO_PCI and DRM_NOUVEAU are `=m`. /usr/bin/dracut lines 1363-1368, 2088 and 2771-2780,
  80base/module-setup.sh:99; `initramfs/lsinitrd.file-cmdline.with-config.txt`,
  `initramfs/modprobe.show-depends-nouveau.with-config.txt`. How a start goes: F9.9 to F9.13. (d) was not tried.
  Of (a) only this was tried: ids on the kernel line replace those of the file (F9.36).
- Sources: https://man7.org/linux/man-pages/man8/modprobe.8.html , https://man7.org/linux/man-pages/man5/modprobe.d.5.html ,
  https://www.kernel.org/doc/html/latest/admin-guide/kernel-parameters.html ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/man/dracut.conf.5.adoc ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/man/dracut.cmdline.7.adoc ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/man/dracut.8.adoc ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/dracut.sh ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/modules.d/80base/module-setup.sh ,
  https://gitlab.com/driverctl/driverctl/-/raw/master/driverctl.8 ,
  https://packages.fedoraproject.org/pkgs/driverctl/driverctl/fedora-45.html ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_VFIO_PCI

**F3.3 Known problems when nouveau is detached at runtime under GNOME.** (medium: community reports, consistent)
- Fedora 35, GA106 (Ampere), GNOME Wayland: `echo 0000:01:00.0 > /sys/bus/pci/drivers/nouveau/unbind`
  froze the system. The log showed drm_mode_config_cleanup WARN, a "leaked fb" allocated by gnome-shell,
  "refcount_t: underflow; use-after-free" and "kernel BUG at lib/list_debug.c:45". Suggested workaround:
  stop nouveau from loading at boot (`rd.driver.blacklist=nouveau modprobe.blacklist=nouveau`).
- GNOME Discourse, June 2026, AD107M swapped nouveau to vfio-pci and back: desktop froze on every VM
  stop. Workaround: udev rules removing the `seat`, `uaccess` and `master-of-seat` tags from the
  nouveau DRM devices.
- mutter honours the udev tag `mutter-device-ignore`. Its own 61-mutter.rules uses it for vkms, e.g.
  `ENV{ID_PATH}=="platform-vkms", TAG+="mutter-device-ignore"`. The tag is respected at startup as well
  as on hotplug since 2021.
- Sources: https://discussion.fedoraproject.org/t/problems-when-unbind-nvidia-gpu-from-nouveau-driver/74306 ,
  https://discourse.gnome.org/t/desktop-freezes-after-driver-for-secondary-gpu-gets-replaced/35314 ,
  https://raw.githubusercontent.com/GNOME/mutter/main/data/61-mutter.rules ,
  https://lists.gnome.org/archives/commits-list/2021-June/msg02190.html
- Design: with managed='yes' while nouveau owns the RTX 3070 Ti, either keep mutter off the card (udev
  tag rule, which is a host change and needs rollback) or bind vfio-pci early. Either way, test 20
  start/stop cycles on hardware.

**F3.4 nouveau runs GSP-RM firmware on Turing/Ampere by default now; nova-core is off in Fedora.** (medium)
(kernel config checked on Fedora 45, 22 Dec 2026)
- The `DRM_NOUVEAU_GSP_DEFAULT` Kconfig is gone from upstream (patch series "Remove
  DRM_NOUVEAU_GSP_DEFAULT config", 2025). The old path remains available with `nouveau.config=NvGspRm=0`.
- Fedora/ark: `CONFIG_DRM_NOUVEAU=m`, `# CONFIG_NOVA_CORE is not set`. The installed kernel has the same values,
  and nouveau drives the RTX on the reference PC. Whether it runs GSP firmware there was not checked.
- Sources: https://raw.githubusercontent.com/torvalds/linux/master/drivers/gpu/drm/nouveau/Kconfig ,
  https://lists.freedesktop.org/archives/nouveau/2025-August/048469.html ,
  https://lists.freedesktop.org/archives/nouveau/2025-June/047994.html ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_DRM_NOUVEAU ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_NOVA_CORE
- Design: on a clean F45 install nouveau binds the 3070 Ti and loads GSP firmware. Whether runtime unbind
  with GSP active is clean has not been verified; test it on hardware.

**F3.5 What vendors recommend.** (Proxmox high; RHEL medium, from search summary because the page returned 403)
- Proxmox: blacklist the host driver, or `options vfio-pci ids=...`, or `softdep <driver> pre: vfio-pci`;
  "For both methods you need to update the initramfs and reboot after that".
- The RHEL 10 Windows-VM GPU chapter uses `driverctl set-override <bdf> vfio-pci`.
- Fedora: no official GPU-passthrough doc page was found.
- Arch wiki: could not be fetched (Anubis); its claims are not used here.
- Sources: https://pve.proxmox.com/wiki/PCI(e)_Passthrough ,
  https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10/html/configuring_and_managing_windows_virtual_machines/managing-gpu-devices-in-virtual-machines

**F3.6 nouveau is in the F45 initramfs of a PC with an NVIDIA card.** (high; corrected 22 Dec 2026)
- Fedora 42 made Plymouth "use the simpledrm kernel mode setting (kms) device by default".
- dracut 45plymouth `depends()` returns `simpledrm` when UseSimpledrm>=1 in /etc/plymouth/plymouthd.conf
  or /usr/share/plymouth/plymouthd.defaults; otherwise it returns `drm`.
- Fedora 45 does not set that key. plymouthd.defaults has `UseSimpledrmNoLuks=1`, which dracut 111 does not read,
  and plymouthd.conf holds only comments. So the plymouth module asks for `drm`, not for `simpledrm`.
- 45drm in hostonly mode installs DRM modules matching the modaliases of present PCI/platform devices,
  so nouveau.ko.xz is in the image. snd_hda_intel is not. simpledrm is built into the kernel
  (`CONFIG_DRM_SIMPLEDRM=y`).
- Checked: plymouthd.defaults:8 (plymouth-26.134.222-6.fc45), 45plymouth/module-setup.sh:20-35 and
  45drm/module-setup.sh:27-43 (dracut-111-4.fc45); `initramfs/lsinitrd.listing.without-config.txt`, an image built
  in a container, whose /sys shows the PCI devices of the reference PC. The images in /boot of that PC are
  root-only and were not read. The earlier text left the answer open and F8.5 assumed simpledrm.
- Sources: https://www.fedoraproject.org/wiki/Changes/PlymouthUseSimpledrm ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/modules.d/45plymouth/module-setup.sh ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/modules.d/45drm/module-setup.sh
- Design: do not rely on nouveau being absent from (or present in) the initramfs. The `force_drivers`
  path works in both cases (F9.9). Check with `sudo lsinitrd` on hardware.

**F3.7 Rolling back early binding.** (high for the mechanism) (checked on Fedora 45, 22 Dec 2026)
- Remove the kernel arguments with grubby (F2.2), delete the blueVM modprobe.d and dracut.conf.d files,
  run `dracut -f --regenerate-all`, then reboot. For driverctl, use `driverctl unset-override <bdf>`.
- The host does not use the NVIDIA GPU (iGPU drives the display, no NVIDIA driver), so a failed or
  partial early bind leaves the GPU unavailable to the host but the host still boots normally.
- Checked in a VM with emulated devices: once the two files are removed and the image is rebuilt, both functions
  are back on their native drivers, and the system starts normally in both states while another GPU is the primary
  display. Each image was built with one `dracut --force IMAGE KVER`, not with `--regenerate-all`.
  `initramfs/boot.k-boot-vm-built-with-config.txt`, `boot.k-boot-vm-built-without-config.txt` and
  `boot.i-secondary-with-config.txt`. If the card is the primary display, the host has no picture (F9.11).
- Design: setup-vfio, if added, records every created file and every regenerated initramfs kver for
  rollback.

## 4. libvirt hooks

**F4.1 Location and the qemu.d directory.** (high) (checked on Fedora 45, 22 Dec 2026)
- "In Linux distributions such as Fedora and RHEL, this is /etc/libvirt/hooks/".
- "Since 6.5.0, you can also place several hook scripts in the directory /etc/libvirt/hooks/qemu.d/.
  They are executed in alphabetical order after main script."
- The script "must have its execute bit set (e.g. chmod o+rx qemu)". F45 ships libvirt 12.6.0.
- Checked: hooks/qemu runs first, then every executable entry of qemu.d in byte order of the names. Any execute
  bit counts (mode 0601 runs). Hidden names, `backup~`, `bluevm.rpmsave` and links to executable files run too.
  Files with 0600 or 0644, directories and dangling links are skipped. `hook/container/transcripts/09` and `10`;
  virhook.c:398-460 and virfile.c:2182-2194 (v12.6.0).
- Source: https://libvirt.org/hooks.html

**F4.2 Arguments and operations.** (high; corrected 22 Dec 2026)
- Arguments: object name (domain name), operation, sub-operation, extra argument; '-' when unused.
- QEMU operations: `prepare begin -`, `start begin -`, `started begin -`, `stopped end -`,
  `release end <shutoff-reason>` (the reason is passed "since 10.5.0; before that '-' was passed"),
  `migrate begin`, `restore begin`, `reconnect begin`. `attach` is in the name table, but nothing in 12.6.0
  calls it (the earlier text listed it as an operation).
- Attaching or detaching a device, reset, suspend and resume call no hook.
- Possible reasons include `failed` and `shutdown`. Seen: `destroyed`, `failed`, `saved`, `crashed`, `daemon`.
- "The guest hook scripts ... are also given the full XML description for the domain on their stdin."
- virhook.c tables: QemuOp = start, stopped, prepare, release, migrate, started, reconnect, attach,
  restore; Subop = -, begin, end.
- Checked: `hook/container/transcripts/01`, `01b`, `02`, `12b`, `12e`, `13`, `22` and `24`. The only calls in the
  QEMU driver are in qemu_process.c:5226, 9472, 9619 and 10095, qemu_driver.c:6039 and qemu_migration.c:3547. The
  XML on stdin holds the `<metadata>` and gives memory in KiB; it has no `id` at restore and release. `migrate`
  and a guest that shuts itself down were not run.
- Sources: https://libvirt.org/hooks.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virhook.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu_process.c

**F4.3 Exit-status semantics.** (high) (checked on Fedora 45, 22 Dec 2026)
- prepare and start: "if any location fails, the guest is not started".
- qemu.d: "In case any script returns failure common process will be aborted, but all scripts from the
  directory will are executed" [sic].
- stopped and release: return values are ignored, "we can't stop the operation even if the script
  raised an error".
- reconnect: "If the script fails, the existing QEMU process will be killed off". In
  qemuProcessReconnect, `if (hookret < 0) goto error;` leads to qemuProcessStop.
- migrate and restore: the script is a filter. Its stdout is passed to the next script; empty output
  leaves the XML unchanged.
- Checked: all of the above except `migrate`. A failing `started` hook stops the new VM as well. The other scripts
  still run after one has failed, and the client sees only the text of the LAST one that failed. After a failed
  `reconnect` the domain is `shut off (daemon)`. `hook/container/transcripts/02` to `05`, `08`, `09b`, `12b`,
  `13c` and `13d`.
- Sources: https://libvirt.org/hooks.html , qemu_process.c (above)
- Design: the hook must exit 0 for every operation it does not handle, especially `reconnect`, and must
  never write to stdout. Errors go to stderr.

**F4.4 A failed prepare hook is followed by stopped/release hooks.** (high) (checked on Fedora 45, 22 Dec 2026)
- qemuProcessInit assigns `vm->def->id` before running the prepare hook. On failure it does
  `goto stop`, which calls `qemuProcessStop(vm, VIR_DOMAIN_SHUTOFF_FAILED, ...)`.
- qemuProcessStop runs the `stopped end` hook and then the `release end` hook with reason `failed`.
- Checked: `hook/container/transcripts/02`; the state afterwards is `shut off (failed)`. qemu_process.c:6018-6021
  and 9468-9475 (v12.6.0).
- Source: https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu_process.c
- Design: the release path must undo only what prepare recorded (for example a per-domain-UUID state
  file holding the pages actually added) and must be idempotent. A failed prepare must not cause release
  to free pages that existed before.

**F4.5 Error reporting.** (high) (checked on Fedora 45, 22 Dec 2026)
- "Exit 0: the libvirt daemon regards this as successful and performs no logging of it." On non-zero exit
  it "logs its return code, and additionally logs anything on stderr".
- virCommandRun captures stdout/stderr itself, and virCommandWait builds the error
  `"Child process (%1$s) unexpected %2$s%3$s%4$s"`, appending `: <stderr>`. virhook reports it as
  VIR_ERR_HOOK_SCRIPT_FAILED, so the client (virt-manager) sees the stderr text.
- Checked: the client gets `Hook script execution failed: internal error: Child process (LC_ALL=C PATH=...
  /etc/libvirt/hooks/qemu.d/bluevm NAME prepare begin -) unexpected exit status 1: ` followed by the complete
  stderr, also several lines or 320 KB; control bytes pass through. With exit 0 stderr is neither shown nor logged.
  Exception: when prepare refuses while a managed save is restored, the client sees an error of `libvirt_iohelper`
  instead of the hook's text; the saved state is kept. `hook/container/transcripts/02`, `06` to `06d` and `13b`.
- Sources: https://libvirt.org/hooks.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/vircommand.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virhook.c
- Design: write one short, actionable stderr line (for example pages requested/obtained and the
  suggested fix). It will be in English because of LC_ALL=C (F4.6).

**F4.6 Hook environment.** (high) (checked on Fedora 45, 22 Dec 2026)
- virCommandAddEnvPassCommon sets `LC_ALL=C` and passes through only LD_PRELOAD, LD_LIBRARY_PATH,
  DYLD_*, PATH, HOME, USER, LOGNAME and TMPDIR. The hook runs as root.
- Checked under systemd: the hook gets exactly `LC_ALL=C`, `PATH=/usr/local/bin:/usr/bin` and `USER=root`; HOME is
  not set. It runs as uid 0 with cwd `/`, umask 0022, pipes on descriptors 0 to 2 and the SELinux domain
  virtqemud_t. `hook/vm/04-hook-environment.txt`; vircommand.c:1435-1460.
- Source: vircommand.c (above)
- Design: messages are not localized. The hook must not depend on the user environment; use absolute
  paths.

**F4.7 Hooks must never call libvirt.** (high) (checked on Fedora 45, 22 Dec 2026)
- "A hook script must not call back into libvirt, as the libvirt daemon is already waiting for the
  script to exit. A deadlock is likely to occur."
- Checked: while a prepare hook of 30 s runs, `list`, `list --all`, `domstate` and `dumpxml` of that VM and a
  `define` of another one wait until it ends (28.1 s). The deadlock itself was not provoked.
  `hook/container/transcripts/14-slow-prepare.txt`.
- Source: https://libvirt.org/hooks.html
- Design: no virsh and no `import libvirt` in the hook. Read the domain name from argv and the
  `<metadata>` from the stdin XML only.

**F4.8 Script discovery and reload.** (high; corrected 22 Dec 2026)
- Docs: a script added while the daemon runs "won't be used until the libvirt daemon next starts". That is not the
  whole truth; a reload is enough:
  - no qemu hook was known and a first one is installed: it is not used until a SIGHUP or a restart;
  - a qemu hook was already known, or a file is replaced: the new file is used at the next operation;
  - a file is removed: it is no longer called, without a reload and without an error.
- Code: virHookInitialize() runs at daemon start, lazily (`virHooksFound == -1`), and again on daemon
  RELOAD/SHUTDOWN ("this is being reset on SIGHUP"). The daemon's SIGHUP handler calls the RELOAD
  hook path.
- virtd.service.in: `Type=notify-reload`, `ExecReload=/bin/kill -HUP $MAINPID`,
  `Environment=..._ARGS="--timeout 120"`. The daemon exits when idle and socket activation restarts it;
  while domains run it holds an inhibitor.
- Non-executable files in qemu.d are skipped. Executable files are run with no name filtering, sorted
  with strcmp, so executable temp or backup files would run.
- Checked: `hook/container/transcripts/11` to `11f`, `hook/vm/03` and `03b`; virhook.c:129-226 and 357-363,
  remote_daemon.c:452-489 (v12.6.0). The unit has `KillMode=process`. A good reload logs the harmless `Drivers are
  not initialized, reload ignored`, because systemd's own SIGHUP and ExecReload send two signals. When a reload
  fails: F9.21.
- Sources: https://libvirt.org/hooks.html , virhook.c (above),
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/remote/remote_daemon.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/virtd.service.in
- Design: after a first `install-hooks`, run `systemctl try-reload-or-restart virtqemud.service`; `remove-hooks`
  needs no reload (F9.22). Running VMs are unaffected (KillMode=process), and a restart triggers `reconnect` (see
  F4.3). Never leave an executable temp or backup file inside qemu.d: create the temp file in /etc/libvirt/hooks/
  (only the files named after drivers there are executed) or keep it 0600 until the rename.

**F4.9 The hooks directory is not shipped by the libvirt package.** (high) (checked on Fedora 45, 22 Dec 2026)
- upstream libvirt.spec.in and src/meson.build contain no `hooks` entry.
- Checked: no libvirt package of Fedora 45 holds a path with `hooks` (`hook/container/transcripts/20`;
  `rpm -qla 'libvirt*'` on the reference PC, 12.6.0-2.fc45). /etc/libvirt itself is 0700 root:root, as libvirt-libs
  ships it, so a normal user cannot see whether hooks/ exists.
- Source: https://gitlab.com/libvirt/libvirt/-/raw/master/libvirt.spec.in
- Design: `install-hooks` creates /etc/libvirt/hooks and qemu.d (root:root 0755) and records which
  directories it created, so rollback can remove them only if empty.

**F4.10 SELinux label and domain for hooks on Fedora 45.** (high; corrected 22 Dec 2026)
- File context: `/etc/libvirt/hooks(/.*)?  system_u:object_r:virt_hook_t:s0`. This is more specific
  than `/etc/libvirt/.*/.*` (virt_etc_rw_t), so restorecon gives `virt_hook_t`.
- virt.te declares `type virt_hook_t, virt_file_type;`, `type virt_hook_unconfined_t;`, and
  `gen_tunable(virt_hooks_unconfined, false)`. The only domain transition defined is
  `domtrans_pattern(virtnetworkd_t, virt_hook_t, virt_hook_unconfined_t)`, under that tunable. There is
  no `virt_hook_*_exec_t` type.
- Both the f45 and rawhide branches contain `permissive virtqemud_t;`. So the qemu hook runs in
  virtqemud_t (no transition), and what the policy does not allow is logged as AVC, not denied.
- Not everything the hook does is logged, as the earlier text said. Logged are `execute` and `execute_no_trans` on
  the hook file itself, a write to /proc/sys/vm/compact_memory, and write, setattr or unlink on files in /run/bluevm
  that root created first. Writes to nr_hugepages and node*/compact (sysfs_t) are allowed and leave no record.
- Checked: setools over /etc/selinux/targeted/policy/policy.35 of selinux-policy-targeted-45.23-1.fc45
  (`hook/selinux/01` to `05`), and the records of a VM in enforcing mode (`hook/vm/05`, `06`, `07`, `12`, `14`).
  45.34-1.fc45 (updates) and 45.34-1.fc46 (rawhide) have the same rules.
- Sources: https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/contrib/virt.fc ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/contrib/virt.te ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/f45/policy/modules/contrib/virt.te
- Design: no custom SELinux module and no permissive switch needed. Run restorecon on hook files and
  watch for AVCs (`ausearch -m AVC`) in hardware tests. If Fedora later makes virtqemud_t enforcing without new
  rules, the first thing to fail is starting the hook, and with it every VM start (F9.25). The missing rules are
  `execute` and `execute_no_trans` on virt_hook_t files, and a write to sysctl_vm_t for compact_memory, for which
  the hook has node*/compact as a fallback.

## 5. Hugepages

**F5.1 Interfaces.** (high) (checked on Fedora 45, 22 Dec 2026)
- /proc/sys/vm/nr_hugepages controls the default-size pool.
- /sys/kernel/mm/hugepages/hugepages-<size>kB/ contains nr_hugepages, nr_hugepages_mempolicy,
  nr_overcommit_hugepages, free_hugepages, resv_hugepages and surplus_hugepages.
- Per NUMA node: /sys/devices/system/node/node*/hugepages/hugepages-<size>kB/{nr_hugepages,
  free_hugepages, surplus_hugepages}.
- /proc/meminfo has HugePages_Total, HugePages_Free, HugePages_Rsvd and HugePages_Surp.
- Checked with kernel 7.2.11-300.fc45 in a VM (`misc/out/hugepages/format.txt`): each file holds a decimal number and
  a newline. nr_hugepages, nr_hugepages_mempolicy and nr_overcommit_hugepages are 0644 root, the others 0444. The
  1 GiB directory also has `demote` and `demote_size`. /proc/sys/vm/nr_hugepages counts persistent pages only, the
  sysfs file persistent plus surplus.
- Source: https://www.kernel.org/doc/html/latest/admin-guide/mm/hugetlbpage.html

**F5.2 Allocation may be partial; always read the result back.** (high) (checked on Fedora 45, 22 Dec 2026)
- "The success or failure of huge page allocation depends on the amount of physically contiguous
  memory". Administrators should "verify the number of huge pages actually allocated by checking the
  sysctl or meminfo".
- The pool allocator uses `__GFP_RETRY_MAYFAIL` (alloc_buddy_frozen_folio). Such allocations "may fail,
  but only when there is genuinely little unused memory" and "do not directly trigger the OOM killer";
  their failure "indicates" OOM is likely soon.
- Checked: in a VM with 2 GiB a request for 1000000 pages gave 893 without any error and left MemAvailable at 0;
  lowering the pool gave the memory back (`misc/out/hugepages/too-large.txt`). So the memory floor in the hook is the
  only protection against a request that is too large.
- Sources: hugetlbpage (above), https://raw.githubusercontent.com/torvalds/linux/master/mm/hugetlb.c ,
  https://raw.githubusercontent.com/torvalds/linux/master/include/linux/gfp_types.h
- Design: the hook writes the target count, reads nr_hugepages/free_hugepages back, and on shortfall
  restores the previous value and fails prepare.

**F5.3 Freeing.** (high) (checked on Fedora 45, 22 Dec 2026)
- Lowering nr_hugepages returns free pages immediately. In-use pages are converted "to surplus huge
  pages" and freed when released.
- Checked: with 10 pages, 6 of them in use, writing 2 gives nr 6, free 0, surplus 4. Pages that are reserved but not
  touched yet count like pages in use. `misc/out/hugepages/in-use.txt` and `reserved.txt`.
- Source: hugetlbpage (above)
- Design: at `release end` QEMU has exited, so writing back the pre-VM count frees the pages.

**F5.4 Compaction.** (high) (checked on Fedora 45, 22 Dec 2026)
- `compact_memory` is "Available only when CONFIG_COMPACTION is set" (Fedora: =y). Writing 1 compacts
  all zones.
- `compaction_proactiveness` defaults to 20.
- `drop_caches`: "use outside of a testing or debugging environment is not recommended".
- Checked: compact_memory is 0200, so not even root can read it; `compaction_proactiveness` is 20 on the reference
  PC. In VMs with fragmented memory one compaction and one retry helped very differently (37 to 315 pages, 95 to
  197, 43 to 80, but also 46 to 50 and 51 to 51), and up to five more rounds added at most 2 pages
  (`misc/out/hugepages/rounds-*.txt`).
- Sources: https://www.kernel.org/doc/html/latest/admin-guide/sysctl/vm.html ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_COMPACTION
- Design: compact once and retry once, as ARSITEKTUR plans. Do not drop caches.

**F5.5 1 GiB pages at runtime are best-effort.** (high) (checked on Fedora 45, 22 Dec 2026)
- Runtime gigantic allocation exists when CONFIG_ARCH_HAS_GIGANTIC_PAGE and CONFIG_CONTIG_ALLOC are set.
  alloc_gigantic_frozen_folio tries the hugetlb CMA area first, then alloc_contig.
- Fedora x86: `CONFIG_CMA=y` (fedora/generic/x86), which provides CONTIG_ALLOC, and `COMPACTION=y`.
- The docs say boot-time allocation is "the most reliable method of allocating huge pages as memory has
  not yet become fragmented".
- `hugetlb_cma=<size|%>` reserves "a CMA area of given size and allocate gigantic hugepages using the CMA
  allocator". When it is set, boot-time gigantic allocation is skipped. `hugetlb_cma_only` also exists.
- Checked: right after boot a VM with 3 GiB made one 1 GiB page in about 0.1 s; a VM with 2 GiB made none and
  reported no error. `hugetlb_cma=1G` and pages reserved at boot work. The installed kernel has CMA, CONTIG_ALLOC
  and ARCH_HAS_GIGANTIC_PAGE `=y`. `misc/out/hugepages/1g.txt`, `3g-1g.txt`, `3g-cma-1g.txt` and
  `3g-boot-reserved-1g.txt`.
- Sources: hugetlb.c (above), https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/fedora/generic/x86/CONFIG_CMA ,
  kernel-parameters, hugetlbpage (above)
- Design: the guaranteed mode can be boot parameters (`hugepagesz=1G hugepages=N`, or
  `default_hugepagesz=1G`) or `hugetlb_cma=24G`, which lets the host use the area for movable pages
  while the VM is off. Treat runtime 1G allocation without CMA as best-effort.

**F5.6 Overcommit (surplus pages).** (high) (checked on Fedora 45, 22 Dec 2026)
- `nr_overcommit_hugepages`: "The maximum is nr_hugepages + nr_overcommit_hugepages". Surplus pages are
  taken from the normal pool on demand and returned when unused.
- Checked: the surplus pages are made when the memory is mapped, not when it is first touched. A mapping beyond
  nr + overcommit fails with ENOMEM (`misc/out/hugepages/overcommit.txt`).
- Sources: vm.html, hugetlbpage (above)
- Design: an alternative to an explicit pool, but allocation then happens inside QEMU's start. The
  explicit pool in the prepare hook gives a clearer error.

**F5.7 hugetlbfs mounts and libvirt.** (high) (checked on Fedora 45, 22 Dec 2026)
- systemd `dev-hugepages.mount`: `What=hugetlbfs`, `Where=/dev/hugepages`, `Options=nosuid,nodev`,
  `ConditionPathExists=/sys/kernel/mm/hugepages`.
- Mount option `pagesize=`: "If pagesize is not specified the platform's default huge page size ... will
  be used".
- qemu.conf: with `hugetlbfs_mount` unset, libvirt looks up a hugetlbfs mount in /proc/mounts. "The size
  of huge page served by specific mount point is determined by libvirt at the daemon startup". Guests
  create backing files under `$MOUNTPOINT/libvirt/qemu`. `memory_backing_dir` defaults to
  /var/lib/libvirt/qemu/ram (file backing only).
- Checked: the mount unit of systemd-262-3.fc45 also has `ConditionCapability=CAP_SYS_ADMIN` and
  `ConditionVirtualization=!private-users`. /proc/mounts shows a mount for 1 GiB pages as `pagesize=1024M`. A mount
  made while virtqemud runs is found after a restart of virtqemud, not after a reload (`hook/vm/11`). Without any
  mount a start fails with `hugetlbfs filesystem is not mounted or disabled by administrator config`.
- Sources: https://raw.githubusercontent.com/systemd/systemd/main/units/dev-hugepages.mount ,
  hugetlbpage (above), https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu.conf.in
- Design: 2M pages work out of the box. 1G pages need an extra mount with `pagesize=1G` (or
  `default_hugepagesz=1G`) and a virtqemud restart after the mount appears.

**F5.8 Effect on the host when too many pages are reserved.** (high; corrected 22 Dec 2026)
- "Pages that are used as huge pages are reserved inside the kernel and cannot be used for other
  purposes"; "Huge pages cannot be swapped out under memory pressure".
- Fedora enables systemd-oomd. On Fedora 45 it kills when memory pressure stays above 80% for 20 s, on system.slice
  and on the slices of the user manager. The earlier text had the F34 numbers, 50% on `user@.service` and a rule for
  swap use above 90%; the package has neither now. machine.slice, which holds the VMs, is not watched.
- The kernel defines no "safe limit".
- Checked on the reference PC (systemd-oomd-defaults-262-3.fc45): /usr/lib/systemd/oomd.conf.d/10-oomd-defaults.conf,
  and 10-oomd-per-slice-defaults.conf in /usr/lib/systemd/system/system.slice.d and /usr/lib/systemd/user/slice.d.
- Sources: hugetlbpage (above), https://fedoraproject.org/wiki/Changes/EnableSystemdOomd
- Design: bluevm-host and the hook should refuse a pool that leaves less than a configured host reserve
  (ARSITEKTUR plans about 6–7 GB on 32 GB) after accounting MemAvailable, iGPU UMA and existing pools.
  Otherwise desktop apps can be killed by oomd rather than the VM failing cleanly.

## 6. polkit and pkexec

**F6.1 Action files and rules.** (high) (checked on Fedora 45, 22 Dec 2026)
- Action files are installed "into the /usr/share/polkit-1/actions directory".
- `<defaults>` has `allow_any`, `allow_inactive` and `allow_active`, with values `no`, `yes`, `auth_self`,
  `auth_admin`, `auth_self_keep`, `auth_admin_keep`. The `_keep` variants keep the authorization "for a
  brief period (e.g. five minutes)"; the backend default is `5 * 60` seconds.
- JS rules are read from /etc/polkit-1/rules.d, /run/polkit-1/rules.d, /usr/local/share/polkit-1/rules.d
  and /usr/share/polkit-1/rules.d, processed in lexical order of basename.
- Checked in the source of polkit-127-5.fc45: action files are read from polkit-1/actions in /etc, /run,
  /usr/local/share and /usr/share (polkitbackendinteractiveauthority.c:306-312), rules from the four directories above
  (polkitbackendduktapeauthority.c:256-262). /usr/share/polkit-1/polkitd.conf has `#ExpirationSeconds=300`.
- Sources: https://raw.githubusercontent.com/polkit-org/polkit/main/docs/man/polkit.xml ,
  https://raw.githubusercontent.com/polkit-org/polkit/main/src/polkitbackend/polkitbackendinteractiveauthority.c

**F6.2 How pkexec picks the action.** (high) (checked on Fedora 45, 22 Dec 2026)
- "By default, the org.freedesktop.policykit.exec action is used". Its defaults are auth_admin for
  any, inactive and active, with the message "Authentication is required to run a program as another
  user".
- A custom action is selected through `org.freedesktop.policykit.exec.path` set to "the full path of the
  program".
- `org.freedesktop.policykit.exec.argv1` restricts the match to a given first argument. It is needed for
  interpreter wrappers ("otherwise it will match any pkexec invocation of /usr/bin/python scripts").
- Messages may reference variables such as `$(user)`.
- Header: `<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD polkit Policy Configuration 1.0//EN"
  "http://www.freedesktop.org/software/polkit/policyconfig-1.dtd">`.
- Checked with the real polkitd and pkexec and a test agent (`misc/out/polkit/`): data/bluevm/org.bluevm.host.policy.in
  is valid against the installed DTD, and all 9 blueVM actions are chosen as designed. pkexec resolves the program
  with realpath() first, so a call through /usr/sbin, a link or a bare program name finds the same action. The
  generic action shows pkexec's own text, ``Authentication is needed to run `<shortened command>' as the super
  user``, not the message of its policy file. pkexec.c:303-371, 709 and 887 (polkit-127-5.fc45).
- Sources: https://raw.githubusercontent.com/polkit-org/polkit/main/docs/man/pkexec.xml ,
  https://raw.githubusercontent.com/polkit-org/polkit/main/actions/org.freedesktop.policykit.policy.in
- Design: ship data/bluevm/<id>.policy with exec.path = the installed helper's absolute path and
  auth_admin. Add no allow_gui (the helper is not an X11 app).

**F6.3 pkexec's sanitized environment.** (high; corrected 22 Dec 2026)
- Only these variables of the caller are kept: SHELL, LANG, LINGUAS, LANGUAGE, LC_COLLATE, LC_CTYPE, LC_MESSAGES,
  LC_MONETARY, LC_NUMERIC, LC_TIME, LC_ALL, TERM, COLORTERM. DISPLAY and XAUTHORITY are kept only with
  the allow_gui annotation, which is "discouraged ... should only be used for legacy programs".
- For root, PATH is set to `/usr/sbin:/usr/bin:/sbin:/bin:<home>/bin`. HOME, USER, LOGNAME and
  PKEXEC_UID (the caller's uid) are set.
- Missing in the earlier text: pkexec also sets SUDO_UID and SUDO_GID to the caller's ids, and PAM adds
  XDG_RUNTIME_DIR, XDG_SESSION_ID, XDG_SESSION_CLASS and XDG_SESSION_TYPE.
- Values are validated: SHELL must be in /etc/shells, and values other than XAUTHORITY must not contain
  "/", "%" or "..". Such a value ends pkexec with 127 before any prompt, for example `The value for environment
  variable LANGUAGE contains suspicious content`.
- The working directory becomes the target user's home unless `--keep-cwd` is given.
- Each run is logged ("Executing command").
- Checked: pkexec.c:452 and 983-1000 (polkit-127-5.fc45); `misc/out/polkit/authorized.txt` and
  `suspicious-lang.txt`.
- Sources: pkexec.xml (above), https://raw.githubusercontent.com/polkit-org/polkit/main/src/programs/pkexec.c
- Design: PYTHONPATH and LD_* are dropped. The repo wrapper still works because it inserts
  `os.path.dirname(__file__)` into sys.path. Arguments must be absolute paths (cwd becomes /root).
  Translations still work because LANG/LC_* are kept.

**F6.4 Program path, subject, details and exit codes.** (high) (checked on Fedora 45, 22 Dec 2026)
- A relative program is resolved with `g_find_program_in_path`.
- The subject checked is the parent process: `pid_of_caller = getppid ()` plus start time.
- Details `program` (full path) and `command_line` are set. command_line is documented as "do not use
  this for any security checks, it is not secure".
- pkexec "does no validation of the ARGUMENTS passed"; programs should "never implicitly trust user
  input".
- Exit codes: 127 = not authorized or error, 126 = dialog dismissed, otherwise the program's status.
- Checked: 126 comes only from a dismissed prompt. 127 has many causes: a wrong password, no authentication agent, a
  policy that says no, a missing program, a refused environment value. `misc/out/polkit/cancelled.txt`,
  `wrong-password.txt`, `no-agent.txt`, `missing-program.txt`, `suspicious-lang.txt` and `helper-exit-3.txt`.
- Sources: pkexec.xml, pkexec.c (above)
- Design: the GUI runs `/usr/bin/pkexec <absolute helper> <subcommand> ...` as an argv list (no shell).
  The helper re-validates every argument (subcommand allow-list, PCI BDF/ID regexes, bounded integers).
  The helper must not use exit codes 126 or 127 itself.

**F6.5 Running from a source checkout.** (high) (checked on Fedora 45, 22 Dec 2026)
- The exec.path of the packaged action will not match /home/.../bluevm-host, so pkexec falls back to
  org.freedesktop.policykit.exec (auth_admin, generic message showing the full path).
- Running user-writable code as root trusts the checkout.
- Checked: `misc/out/polkit/from-checkout.txt`. The installed helper gets the generic action too when an option comes
  before the subcommand or no subcommand is given (`option-first.txt`, `no-subcommand.txt`).
- Design: acceptable for development, with that warning. Never install a policy whose exec.path points
  into a user-writable tree.

**F6.6 Temporary authorizations (`auth_admin_keep`).** (high) (checked on Fedora 45, 22 Dec 2026)
- They are stored per subject + action. Matching uses process identity (pidfd/pid, or the same UID,
  PPID, cgroup and controlling tty).
- So repeated pkexec calls from the same GUI process within about 5 minutes may not prompt again.
- Checked: with `auth_admin`, which blueVM uses, nothing is kept; a second and a third call prompt again
  (`misc/out/polkit/again-asks-again.txt`). The matching rule was read in the source of polkit-127-5.fc45
  (polkitbackendinteractiveauthority.c:3323-3436 and 3479-3512).
- Source: polkitbackendinteractiveauthority.c (above)
- Design: use `auth_admin` for host-modifying actions. `auth_admin_keep` is acceptable for read-only root
  `check` only if wanted.

**F6.7 The libvirt group.** (high; corrected 22 Dec 2026)
- On Fedora 45 the group comes from a sysusers file, /usr/lib/sysusers.d/libvirt.conf (`g libvirt -`), not from a
  `groupadd` in a package script, as the earlier text said from the upstream spec file. The spec file on its purpose:
  "'libvirt' group is just to allow password-less polkit access to libvirt".
- /usr/share/polkit-1/rules.d/50-libvirt.rules allows members to manage system libvirt without a password
  (`org.libvirt.unix.manage`).
- Checked: both files on the reference PC (libvirt-daemon-common-12.6.0-2.fc45).
- For everybody else polkit asks for a password, and libvirt waits 30 seconds for its answer. After that the call of
  the client ends with VIR_ERR_DBUS_SERVICE, `error from service: Timeout was reached`, also when the password comes
  later.
- Checked (23 Dec 2026, libvirt-libs-12.6.0-2.fc45): `virPolkitCheckAuth()` on a private message bus whose polkit
  never answers came back after 30.0 seconds with this error. The limit is a constant in the call, and virtqemud
  hands the error on as it is (both read in the machine code). The dialog of GNOME was not tried.
- Sources: https://gitlab.com/libvirt/libvirt/-/raw/master/libvirt.spec.in ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/remote/libvirtd.rules

## 7. Safe root writes in /etc

**F7.1 Atomic replace with rename.** (high)
- rename(2): "If newpath already exists, it will be atomically replaced", leaving "no point at which
  another process attempting to access newpath will find it missing".
- It fails with EXDEV across mounts. If newpath is a symlink, "the link will be overwritten".
- renameat2 offers RENAME_NOREPLACE and RENAME_EXCHANGE.
- Python `os.replace`: "If successful, the renaming will be an atomic operation (this is a POSIX
  requirement)".
- Sources: https://man7.org/linux/man-pages/man2/rename.2.html , https://docs.python.org/3/library/os.html

**F7.2 Durability needs a directory fsync too.** (high)
- "Calling fsync() does not necessarily ensure that the entry in the directory containing the file has
  also reached disk. For that an explicit fsync() on a file descriptor for the directory is also needed."
- Python: `f.flush()` then `os.fsync(f.fileno())`.
- Sources: https://man7.org/linux/man-pages/man2/fsync.2.html , https://docs.python.org/3/library/os.html

**F7.3 Refusing symlinks.** (high)
- `O_NOFOLLOW`: "If the trailing component ... is a symbolic link, then the open fails, with the error
  ELOOP". Earlier components are still followed.
- `O_CREAT|O_EXCL`: "symbolic links are not followed".
- `O_TMPFILE` plus `linkat()` needs filesystem support.
- Sources: https://man7.org/linux/man-pages/man2/open.2.html , https://docs.python.org/3/library/os.html
- Design: open each parent directory with `O_DIRECTORY|O_NOFOLLOW`, and create the temp file with
  `os.open(name, O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC, 0o600, dir_fd=d)`. Then write, fsync,
  fchmod/fchown to the final mode (for example 0644; 0755 for hooks), rename, and fsync the directory.

**F7.4 SELinux labels after rename.** (high) (checked on Fedora 45, 22 Dec 2026)
- Moved or renamed files keep their existing label (RHEL "Maintaining SELinux Labels"). The Fedora wiki
  example: a file created in /tmp and moved to /etc "will continue to have tmp_t"; the fix is restorecon.
- Python libselinux: `selinux.restorecon(path, recursive=False, verbose=False, force=False, nthreads=1)`
  calls `selinux_restorecon_parallel()` with `SELINUX_RESTORECON_IGNORE_DIGEST|SELINUX_RESTORECON_REALPATH`.
  `selinux.install(src, dest)` is `shutil.move` plus restorecon.
- Relevant contexts: /etc/default/grub → `bootloader_etc_t`; `/etc/modprobe\.d(/.*)?` →
  `modules_conf_t`; `/etc/libvirt/hooks(/.*)?` → `virt_hook_t`.
- Checked with SELinux enforcing in a VM (`hook/vm/02`): a directory that mkdir makes in /etc/libvirt gets virt_etc_t,
  so hooks/ and qemu.d/ need restorecon once. After that a temporary file made in hooks/ and renamed into qemu.d/ has
  virt_hook_t, and a file made in /tmp keeps user_tmp_t. `matchpathcon` on the reference PC gives the three contexts
  above, and etc_t for /etc/dracut.conf.d and /etc/kernel/cmdline. What restorecon prints: F9.28.
- Sources: https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/7/html/selinux_users_and_administrators_guide/sect-Security-Enhanced_Linux-Working_with_SELinux-Maintaining_SELinux_Labels_ ,
  https://www.fedoraproject.org/wiki/SELinux/mvcpinstall ,
  https://raw.githubusercontent.com/SELinuxProject/selinux/main/libselinux/src/selinuxswig_python.i ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/admin/bootloader.fc ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/system/modutils.fc , virt.fc (F4.10)
- Design: create the temp file in the target directory, so it inherits that directory's label, which is
  correct for modprobe.d, dracut.conf.d and hooks. Run restorecon on the final path after the rename.
  For a file whose label differs from its directory (/etc/default/grub), set the create context from the
  policy before creating the temp file, or leave that file to grubby. Fall back to `/usr/bin/restorecon`
  if python3-libselinux is missing. That path is a link, which `resolve_tool()` cannot run yet (F9.27).

**F7.5 Backups with shutil keep xattrs but not ownership.** (high, docs; medium for security.selinux specifically)
- `copystat()` "also copies the 'extended attributes' where possible" on Linux, but "file owner and group
  are lost as well as ACLs".
- Source: https://docs.python.org/3/library/shutil.html
- Design: keep a backup manifest of path, sha256, mode, uid, gid, SELinux context and whether the file
  existed. Restore with an atomic write, fchown/fchmod and restorecon.

## 8. Fedora 45 Workstation readiness besides IOMMU and hugepages

**F8.1 Package dependency chain.** (high; corrected 22 Dec 2026)
- libvirt-daemon-kvm requires qemu-kvm and the QEMU/network/nodedev/storage drivers.
- libvirt-daemon-driver-qemu 12.6.0-2.fc45 requires swtpm-tools, systemd-container and numad. qemu-common is not on
  its list, as the earlier text said, but on that of qemu-system-x86-core.
- qemu-system-x86-core 11.1.2-1.fc45 requires qemu-common, edk2-ovmf, seabios-bin and seavgabios-bin.
- gnome-boxes requires libvirt-daemon-kvm and libvirt-daemon-config-network. F45 Workstation installs Boxes by
  default: on the reference PC gnome-boxes, libvirt-daemon-kvm, libvirt-daemon, edk2-ovmf and swtpm-tools were
  installed with the OS image, in the same minutes as the kernel. (pagure fedora-workstation #179 discussed
  removing it.)
- Checked: `rpm -q --requires` (`misc/out/host/rpm-requires-*.txt`) and `rpm -q --qf '%{INSTALLTIME:date}'` on the
  reference PC.
- Sources: https://gitlab.com/libvirt/libvirt/-/raw/master/libvirt.spec.in ,
  https://packages.fedoraproject.org/pkgs/libvirt/libvirt-daemon-driver-qemu/fedora-45.html ,
  https://packages.fedoraproject.org/pkgs/qemu/qemu-system-x86-core/fedora-45.html ,
  https://packages.fedoraproject.org/pkgs/gnome-boxes/gnome-boxes/fedora-45.html , https://pagure.io/fedora-workstation/issue/179
- Design: `check` tests the installed packages. Installing them is a host change: offer it with
  confirmation, for example `dnf install @virtualization`, or a minimal set of libvirt-daemon-kvm,
  libvirt-daemon-config-network, edk2-ovmf and swtpm-tools.

**F8.2 Services: modular daemons; presets enable but do not start.** (high) (checked on Fedora 45, 22 Dec 2026)
- Modular daemons have been the Fedora default since F35 ("a default install of libvirt in Fedora is
  only expected to provide the QEMU libvirt daemon").
- fedora-release f45 "presets: Improve virt presets" enables virtqemud.socket, virtqemud-ro.socket,
  virtqemud-admin.socket, virtlogd.socket and virtlockd.socket, next to virtqemud.service.
- libvirt.spec `%posttrans` runs `systemctl --no-reload preset` on newly installed units but does not
  start them.
- Checked on the reference PC: /usr/lib/systemd/system-preset/90-default.preset:78-133
  (redhat-systemd-presets-common-102-3.fc45) and the links in multi-user.target.wants and sockets.target.wants.
  virtqemud.service starts at boot and by its unit file (`--timeout 120`) ends after 120 s without work, so both
  "active" and "inactive" with an active socket are normal; it was running while a virt-manager window was open.
  libvirtd.service exists too, because the libvirt-daemon package is installed, but it is not enabled.
- Sources: https://fedoraproject.org/wiki/Changes/LibvirtModularDaemons ,
  https://public-inbox-communishift-public-inbox-poc.apps.fedora.cj14.p1.openshiftapps.com/git-commits/178635457798.1.2331227510661417654.rpms-fedora-release-4542c709b60e@fedoraproject.org/T/ ,
  libvirt.spec.in (above)
- Design: `check` reports `systemctl is-enabled/is-active virtqemud.socket`. Setup may offer
  `systemctl enable --now virtqemud.socket`; rollback is `disable --now` if blueVM enabled it.

**F8.3 Secure Boot and lockdown need no workaround.** (high) (checked on Fedora 45, 22 Dec 2026)
- Fedora x86 kernels have `CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT=y`, so Secure Boot enables lockdown
  (integrity).
- Only out-of-tree unsigned modules are blocked (kvmfr later needs MOK). kvm_amd, vfio and vfio-pci are
  in-tree.
- Checked on the reference PC as a normal user: the config option, `[integrity]` in /sys/kernel/security/lockdown with
  Secure Boot on, and 1 in /sys/fs/selinux/enforce. That VFIO works in this state was not tried.
- Sources: https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/x86/CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT ,
  kernel-parameters `lockdown=`
- Design: never suggest disabling Secure Boot or lockdown for Phase 4.

**F8.4 Fedora 45 replaces fbcon with kmscon as the default VT console.** (change high; GPU impact unknown)
(checked on Fedora 45, 22 Dec 2026)
- Accepted F45 change: "Install kmscon by default". autovt@.service points to kmsconvt@.service. fbcon
  stays compiled in, and the change can be reverted by not installing kmscon.
- The change page does not say whether kmscon opens every DRM device.
- Checked on the reference PC: kmscon-10.0.4-5.fc45 is installed, and autovt@.service and
  getty.target.wants/kmsconvt@tty1.service in /etc/systemd/system lead to kmsconvt@.service. Whether it opens the
  RTX was not checked.
- Source: https://fedoraproject.org/wiki/Changes/UseKmsconVTConsole
- Design: include kmscon in the runtime-detach hardware test (F3.3). It could hold the nouveau DRM node.

**F8.5 Other F45 points that affect Phase 4.** (corrected 22 Dec 2026)
- dmesg is restricted (F1.7).
- Intel IOMMU is not on by default (F1.5).
- virtqemud_t is permissive (F4.10).
- /usr/sbin is merged into /usr/bin (F2.8).
- systemd-oomd is on (F5.8).
- nouveau is in the initramfs of a PC with an NVIDIA card; dracut's plymouth module asks for all DRM drivers of the
  host, not for simpledrm only (F3.6). The earlier text said "Plymouth uses simpledrm".
- nouveau runs GSP on Ampere (F3.4).
- /usr/bin/restorecon and /usr/bin/modprobe are links to multi-call programs (F9.27).
- There is no Fedora-specific obstacle requiring SELinux to be permissive or Secure Boot to be off.

## 9. Checked with the real Fedora 45 tools

On 22 Dec 2026 the facts above and the simulators of the tests (tests/bluevm_fakes.py) were compared with the real
tools, in the versions that the reference PC has.

**Where it ran**
- Rootless podman containers of registry.fedoraproject.org/fedora:45: grubby, dracut, lsinitrd, modprobe, libvirt with
  QEMU, polkit, logind, rpm, dnf5, dnf5daemon, PackageKit, systemd-tmpfiles and systemctl.
- Small QEMU VMs with emulated devices, started directly by a normal user: kernel-install, grub2-mkconfig and GRUB with
  OVMF; early binding; the hook with SELinux enforcing; restorecon with the same policy loaded but permissive; huge
  pages on the Fedora kernel.
- The system of the reference PC was only read by a normal user: `rpm -q`, `matchpathcon`, world-readable files and
  file modes. Nothing ran on it as root and nothing was changed. No real device was given to a VM or a container. One
  container test named the PC's SMBus controller as a `<hostdev>` with managed='no'; libvirt refused it, and the
  controller kept its driver.
- A container or a VM is not the reference PC. The H items of the design (section 16) stay open until its checklist has
  run there.

**Versions** (all .fc45): grubby 8.40-91, grub2 2.12-81, tuned 2.28.0-1, dracut 111-4, kmod 34.2-6, kernel 7.2.11-300,
libvirt 12.6.0-2, qemu 11.1.2-1, selinux-policy-targeted 45.23-1, policycoreutils 3.11-2, systemd 262-3, polkit 127-5,
rpm 6.1.0-1, dnf5 and dnf5daemon-server 5.4.6.0-3, PackageKit 1.4.0-1, edk2-ovmf 20260812-8. One exception: the VM of
the hook tests had systemd 262.2-1 from the updates repository, so its reload times belong to that version. The review
repeated those that matter most with 262-3 (F9.21, F9.22).

**Independent review.** On the same day a second checker, who had run none of these tests, repeated those behind the
important conclusions in other containers and VMs and compared this text with the raw outputs. That added F9.36 and
corrected or completed F2.1, F2.5, F3.2, F9.1 to F9.3, F9.5, F9.10, F9.13 to F9.15, F9.21, F9.22 and F9.32.

**Raw outputs.** One text file per tool and case; the first line has the package version and the command. They are kept
outside this repository in six directories, grubby/, initramfs/, hook/, misc/, facts/ and review/. Paths in this
document are relative to those. A short path names every file that starts with it: `grubby/out/grubby/40` stands for
all 40-*.txt there.

### Kernel arguments and the boot menu

**F9.1 grubby does not report failed writes, does not sync and takes no lock.** (high)
- With a read-only or full /boot, an immutable entry file, /etc/default/grub or /etc/kernel/cmdline, or a missing sed,
  an ALL update exits 0. Only stderr has the reason, for example `sed: couldn't open temporary file ...: Read-only file
  system`, and grubby goes on with the other files.
- Order of an ALL update: /etc/default/grub, then the entries (a new file and a rename each, mode kept), then
  /etc/kernel/cmdline in place. There is no fsync or sync. Parallel calls lose updates and still exit 0. Four entries
  take 0.19 s.
- Without any entry file, as with an empty or unmounted /boot, an ALL update exits 0 as well and changes only the two
  files in /etc. If /etc/kernel/cmdline is missing too, grubby creates it with the new argument alone, without `root=`,
  and the next kernel would get its arguments from there (F2.3).
- Evidence: `grubby/out/grubby/88`, `89`, `b0` to `b6`, `c1`, `c2` and `e5`; `facts/out/grubby.empty-boot`;
  `review/out/s4/minor/`.
- Design: only reading everything back shows whether a call worked. Log stderr, sync /boot and /etc before a change
  counts as applied, and refuse a change when root sees no entry at all, or when /etc/kernel/cmdline exists without a
  `root=` argument (F2.1).

**F9.2 GRUB_CMDLINE_LINUX: an empty value is left alone, and quoting can break the file.** (high)
- If the value is empty or the line is missing, grubby adds nothing to it. The next grub2-mkconfig then drops the new
  argument from every entry. If the removed token was the only one, the inverse call does not bring it back.
- grubby evaluates the value with the shell and writes it back between double quotes without escaping. Inner double
  quotes or `&` break the file: the shell then sees an empty value (`line 8: 2015 intel_iommu=on: command not found`),
  and grub2-mkconfig exits 127. `$` and a backslash lose characters, and a value that continues on a second line leaves
  a stray line. A line with `+=` or `export` is not updated; but a plain line in front of a `+=` line gets the merged
  value, so the words of the `+=` line count twice afterwards. The inverse call repairs none of this.
- Harmless: single quotes or a `#` inside the value. A value in single quotes works, but comes back in double quotes,
  and a comment behind the value is lost.
- Evidence: /usr/bin/grubby:502-508; `grubby/out/grubby/50` to `53`, `56` to `59` and `d0` to `d8`;
  `grubby/out/kernel-install-vm/G1`, `G2` and `J0` to `J3`; `review/out/s4/grub-cmdline-forms.txt`.
- Design: treat an empty value like a missing file, in the checks too, because a correct change never shows there; and
  refuse a value that is not one plain line. The reference PC has the plain value `"rhgb quiet"`.

**F9.3 Other tools change the options of existing entries.** (high)
- With tuned installed, as on the reference PC, every kernel installation appends `$tuned_params` to `options` and
  `$tuned_initrd` to `initrd` of each normal entry that lacks them, the older ones and the new one. The rescue entry is
  skipped.
- grub2-mkconfig writes new options into every entry, the rescue entry included (F2.4), and so takes `$tuned_params` out
  again. It also runs inside a kernel installation when /etc/default/grub is newer than /etc/kernel/cmdline. A rescue
  entry that `bluevm-host` keeps on the old arguments therefore keeps them only until the next grub2-mkconfig.
- Evidence: /usr/lib/kernel/install.d/92-tuned.install:28-43; `grubby/out/kernel-install-vm/A1`, `A6`, `C0`, `C1`, `E0`
  to `E4` and `F0` to `F4`; `grubby/out/grub-boot/18` and `19`; `review/out/s4/tuned-params.txt`.
- Design: between a change and its undo compare only the tokens of the changed keys, never whole lines.

**F9.4 How the default boot entry is stored and chosen.** (high)
- `sudo grubby --set-default=/boot/vmlinuz-<version>` stores `saved_entry=<entry id>` in grubenv; an unknown kernel
  gives exit 1. grub2-set-default stores its argument as typed and removes `next_entry`. grub2-reboot sets `next_entry`,
  which GRUB uses once.
- As root `grubby --default-index` always exits 0. If saved_entry names no entry, for example after the default kernel
  was removed, it prints an empty line, while GRUB starts the first entry (`--default-kernel` prints that one too).
  Without saved_entry or without grubenv it prints 0.
- A kernel installation makes the new kernel the default, even after `--set-default` (`UPDATEDEFAULT=yes` in
  /etc/sysconfig/kernel, as on the reference PC).
- All this needs `GRUB_DEFAULT=saved`, which the reference PC has. With a number GRUB starts that entry, while grubby
  still answers from saved_entry. With `GRUB_SAVEDEFAULT=true`, which the PC does not have, one start by hand changes
  the default.
- Index 0 is the first entry of `sort -Vr` over the file names, not always the newest kernel. With `MAKEDEBUG=yes` two
  entries have the same kernel path, and a call for that path changes both.
- Evidence: `grubby/out/grubby/34`, `78` and `80` to `97`; `grubby/out/kernel-install-vm/A8`, `A9`, `H1` to `H3`, `I1`
  and `I2`; `grubby/out/grub-boot/05` to `16` and `34`; /usr/lib/kernel/install.d/95-set-boot-entry.install:10-38.
- Design: an empty line means "default entry unknown". Advice to the user names the `--set-default` command.

**F9.5 Fedora's hidden GRUB menu.** (medium: OVMF and emulated keyboards, not the firmware of the PC)
- After a start that did not set `boot_success` the menu shows by itself for 5 s. The user unit
  grub-boot-success.timer sets the flag after two minutes of a user session.
- At the hidden menu one Esc shows the menu and stops its countdown. A second Esc, or one Esc at a visible menu, ends
  at a `grub>` prompt that starts nothing by itself. There `normal` and Enter bring the menu back, with a new countdown
  of 5 s that an arrow key stops, and `exit` started the system.
- F4 or F8 pressed repeatedly show the menu and keep it. Shift, held or tapped, had no effect: GRUB's source accepts a
  held Shift too, but only from a firmware that reports this key by itself, which OVMF did not.
- `sudo grub2-editenv - unset menu_auto_hide` shows the menu at every start.
- Evidence: `grubby/out/grub-boot/01`, `02` and `20` to `37` (the console is in the *-screen.txt files); the same again
  with a USB and with a PS/2 keyboard in `review/out/grub/keys/`; rhboot/grub2, branch fedora-45,
  grub-core/kern/term.c:142-161 (read, not compared with the installed binary).
- Design: a recovery text must not say "hold Shift" or "press Esc repeatedly". After `normal` it must say "press an
  arrow key at once".

**F9.6 Settings and entry files that Fedora's tools do not write.** (high; GRUB's own side medium, from its source)
- Without a GRUB_ENABLE_BLSCFG line everything works as with `true`: grub2-mkconfig writes the same grub.cfg. With
  `false` grubby still exits 0 and changes the entries, but the kernel lines that GRUB then uses do not change.
- Two `options` lines in one entry: `--info` prints them joined, and an update writes the joined list into both. GRUB
  uses only the first line.
- A tab after `options`: `--info` prints args="", and an update replaces the whole line by the new argument. root= is
  lost, and the inverse call does not bring it back.
- Two root= arguments: `--info` prints the first as root= and leaves the second in args.
- Evidence: `grubby/out/kernel-install-vm/K0` to `K6`; `grubby/out/grubby/72` and `f0`;
  `grubby/out/diff/report-cases-special.txt`; for GRUB rhboot/grub2, branch fedora-45,
  grub-core/commands/blscfg.c:549-552 and 837 (read, not compared with the installed binary).
- Design: only a value other than `true` means "no BLS". Refuse the change when an entry shows no root=.

**F9.7 Removing a seeded /etc/kernel/cmdline brings the argument back for the next kernel.** (high)
- grubby creates the file where it was missing (F2.1). If an undo deletes it again, a kernel that is installed before
  the next restart takes its arguments from /proc/cmdline, which still has the removed one.
- Evidence: `grubby/out/kernel-install-vm/B2`, `B4` and `B5`.
- Design: keeping the file, with the old arguments, is the safer undo. A clean Fedora 45 installation has the file, so
  this concerns other hosts only.

**F9.8 BOOT_IMAGE= on /proc/cmdline.** (high)
- `(hd<n>,gpt2)/vmlinuz-<version>` for a normal entry and `(hd<n>,gpt2)/vmlinuz-0-rescue-<machine-id>` for the rescue
  entry. The disk number differs: hd0 in the VM, hd2 on the reference PC.
- Evidence: `grubby/out/grub-boot/01` and `05`; /proc/cmdline of the reference PC (normal entry).

### Early binding and the initramfs

**F9.9 With the two files in the image vfio-pci holds the card before udev starts.** (high for emulated devices)
- In VMs with an emulated AMD or Intel IOMMU vfio-pci took both functions of the slot before systemd-udevd started and
  kept them after the switch to the real root. No DRM node appeared for the slot. An image that the design's own command
  built inside the VM gave the same result.
- One start in seconds: 2.39 dracut-cmdline reads `rd.driver.pre=vfio_pci`, 2.42 dracut-pre-udev starts, 2.48 the ids
  are added, 2.49 systemd-udevd starts, 2.67 the first udev trigger.
- The devices were stand-ins: bochs-display for the GPU, intel-hda for its audio function. The RTX and nouveau with its
  firmware were not tested.
- The kernel line `vfio_pci: add [...]` only says that the module took an id. It also appears when nothing gets bound
  (F9.11).
- Evidence: `initramfs/boot.b-hostonly-amd.txt`, `boot.b-hostonly-intel.txt`, `boot.b-nohostonly-amd.txt` and
  `boot.k-boot-vm-built-with-config.txt`.
- Design: check the driver links in /sys, not the kernel log.

**F9.10 `module_blacklist=vfio_pci` undoes early binding from the GRUB menu.** (high for emulated devices)
- With it modprobe fails (`could not insert 'vfio_pci': Operation not permitted`), both functions get their native
  drivers, the DRM nodes appear and the start goes on.
- `module_blacklist=vfio-pci` with a dash, `modprobe.blacklist=vfio_pci` and `rd.driver.blacklist=vfio_pci` change
  nothing. dracut loads the modules of rd.driver.pre with a plain modprobe, which a modprobe blacklist does not stop.
- It is not the only thing that brings the native drivers back. An IOMMU that is off (`amd_iommu=off` or `iommu=off` on
  an AMD PC, F9.11) and other ids for vfio-pci (F9.36) do so too.
- Evidence: `initramfs/boot.c-*.txt`; dracut-pre-udev.sh:21-28 in `initramfs/source.dracut-excerpts.txt`;
  `review/out/vfio/`.
- Design: print exactly this word as the escape, because no other spelling works. When the native driver is back, look
  for the other two causes as well.

**F9.11 Where early binding does not or must not happen.** (high for emulated devices)
- Without IOMMU groups vfio-pci cannot bind (`probe with driver vfio-pci failed with error -22`), the native drivers
  take both functions, and the start is safe.
- If the slot is the primary display of the firmware, the host has no picture: the kernel gives up the firmware console
  and no DRM device remains. The parameter of F9.10 brings the picture back.
- A USB controller function (class 0x0c03) can never be bound early. xhci_pci and xhci_hcd are built into the Fedora
  kernel (CONFIG_USB_XHCI_PCI=y, modules.builtin:279-280) and bind before the initramfs runs; a softdep line changes
  nothing. A rebind at run time through driver_override worked. The card of the reference PC has only the functions
  .0 and .1.
- Evidence: `initramfs/boot.f-no-iommu.txt`, `boot.h-primary-with-config.txt`, `boot.h-primary-escape.txt` and
  `boot.j-usb-function.txt`; `review/out/vfio/no-iommu.txt`, `amd-iommu-off.txt`, `iommu-off.txt` and `usb-amd.txt`.
- Design: refuse a slot with such a USB function, or bind it at run time.

**F9.12 softdep and force_drivers: one is enough in the normal case, keep both.** (high for emulated devices)
- Ids with force_drivers but without softdep, and ids with softdep but without force_drivers, both ended with both
  functions on vfio-pci. dracut-install follows softdeps, so vfio-pci.ko is in the second image too; it is then loaded
  only when udev loads the native driver.
- If something else forces the native driver early, for example a dracut.conf.d file of the user, only the softdep lines
  keep vfio-pci first.
- Evidence: `initramfs/boot.d-no-softdep-amd.txt`, `boot.e-no-force_drivers-amd.txt`, `boot.l-*.txt` and
  `boot.image.e-hostonly-noforce.txt`.

**F9.13 A fallback or rescue start is decided for each function.** (high for emulated devices)
- An image without the configuration, while the real root has it (an older kernel or the rescue entry): the display
  function stays on its DRM driver, which is in the image. The audio function goes to vfio-pci, because its driver is
  loaded only from the real root, where the softdep loads vfio-pci first.
- If that image has no DRM driver for the card, both functions go to vfio-pci. If it also has snd_hda_intel, both keep
  their native drivers.
- A rescue image that is made again after `setup-vfio` holds the configuration, so it no longer protects the host
  driver. 51-dracut-rescue.install makes the image only when it is missing.
- An image that kernel-install makes for a new kernel after `setup-vfio` holds the configuration too. This was tried in
  a container without the grub2 packages, and nothing was started from that image.
- Evidence: `initramfs/boot.k-boot-vm-built-fallback.txt`, `boot.g-*.txt` and `dracut.disk-use.with-gpu-firmware.txt`;
  `review/out/s5/kernel-install-after-setup-vfio.txt`.
- Design: "the GPU stays with the host driver" is true for the display function only. Look into the rescue image too.

**F9.14 How dracut writes an image, and what its exit status means.** (high)
- If the image exists, dracut writes `<image>.tmp` (mode 0600) and renames it. If not, it writes straight to the final
  name. An old .tmp is overwritten, and its mode goes over to the new image (seen with 0644).
- A healthy run exits 0 and prints nothing where root can log to the journal or to /dev/log, as on the reference PC.
  Elsewhere, as in most containers, it prints one harmless line:
  `dracut[E]: No '/dev/log' or 'logger' included for syslog logging`.
- But dracut also exits 0 when a part is missing: a missing install_items file, an unknown module in force_drivers or a
  missing vfio-pci.ko only gives `dracut-install: ...` and `dracut[E]: FAILED: ...` lines on stderr. In the last two
  cases rd.driver.pre is written all the same.
- Exit 1 with the old image untouched: unknown kernel version, full /boot (dracut removes its .tmp), too little room in
  /var/tmp, missing target directory.
- Exit 1 with the image gone and a complete .tmp left: the final rename failed (`dracut[F]: Move of ... failed`).
- Exit 1 without a reason on stderr and with the new image in place: `sync` failed after the rename. dracut runs this
  sync only on a booted system.
- Evidence: /usr/bin/dracut:3093-3097, 3527-3546 and 3596-3610; dracut-logger.sh:142-160;
  `initramfs/dracut.build.*.txt` and `dracut.fail.*.txt`.
- Design: neither status is enough. Look at the image after every run, and keep stderr in the record. A warning about
  `dracut[E]` lines must leave the harmless one out.

**F9.15 dracut stopped, orphaned or started twice.** (high)
- In 16 cases (SIGINT, SIGTERM, SIGHUP and SIGKILL at four stages) the existing image stayed as it was. A .tmp stays
  only if the signal came during the copy or before the rename. Only SIGKILL leaves a /var/tmp/dracut.dXXXXXX (up to
  215 MiB seen); systemd-tmpfiles removes it after 30 days. The caller sees -15 for SIGTERM, -9 for SIGKILL and 1 for
  SIGINT.
- If the kernel had no image yet, a SIGTERM or SIGKILL during the copy leaves a cut-off image under the final name,
  because there is no .tmp then (F9.14). `lsinitrd -f` still printed the right bytes from it, with exit 2.
- A dracut whose parent was killed runs to its end, replaces the image and holds an inherited lock until then (9.3 and
  10.3 s here).
- Two runs for the same image share its .tmp. In one of three trials no image was left, although one run had exited 0.
  In five trials of the review the image was there each time, so this is a matter of timing.
- Evidence: `initramfs/dracut.killed.*.txt`, `dracut.orphan.*.txt` and `dracut.parallel.*.txt`;
  `review/out/s5/dracut-kill.txt` and `dracut-parallel.txt`; /usr/bin/dracut:3527-3546;
  /usr/lib/tmpfiles.d/tmp.conf:12.
- Design: never two runs at once. Check at the end that every image still exists. After an interrupted run for a kernel
  without an image, the cut-off image has to be removed.

**F9.16 What lsinitrd answers.** (high)
- `lsinitrd -f FILE IMAGE`: exit 0 and the exact bytes if FILE is in the image; exit 0 with empty stdout and stderr if
  it is not; exit 1 with the usage text if IMAGE is missing; exit 2 if IMAGE is unreadable, cut off or empty. A cut-off
  image can still print the right bytes with exit 2.
- A listing of an unreadable or damaged image exits 6. Listed paths have no leading slash, and vfio-pci-core.ko.xz is
  listed next to vfio-pci.ko.xz.
- Evidence: `initramfs/lsinitrd.*.txt`.
- Design: an image holds the configuration only with exit 0 and equal bytes, and does not hold it only with exit 0 and
  empty output. Every other answer means "unknown".

**F9.17 What modprobe -R answers.** (high)
- `nouveau` and `snd_hda_intel` for the two functions of the RTX, also for a normal user. Built-in drivers are answered
  like modules (`xhci_pci`).
- Nothing matches: exit 1, empty stdout and `modprobe: FATAL: Module <alias> not found in directory ...` on stderr. That
  means "no native driver", not a broken tool.
- Evidence: `initramfs/modprobe.R-*.txt`.

**F9.18 Size and time of one image.** (medium: built in a container that sees the devices of the PC)
- 173.7 MB for a host-only image with the GPU firmware packages of the PC (41.6 MB without them), built in 21 s with up
  to 379 MiB in /var/tmp. With the options of the rescue image: 199.4 MB and 434 MiB.
- /boot of the reference PC has 2 GiB, and one kernel is installed. The free space there was not read.
- Evidence: `initramfs/dracut.disk-use.with-gpu-firmware.txt` and `dracut.build.with-gpu-firmware.txt`.
- Design: the space check must count /var/tmp too.

**F9.36 Other ids for vfio-pci win over those in bluevm-vfio.conf.** (high for emulated devices; found by the review)
- The module uses only the last `ids=` that it gets. modprobe joins the .conf files of /etc/modprobe.d, /run/modprobe.d,
  /usr/local/lib/modprobe.d and /usr/lib/modprobe.d in the order of their names (of two files with the same name only
  the one in /etc counts) and puts the kernel command line last. `vfio-pci` and `vfio_pci` mean the same there.
- A second file that sorts after bluevm-vfio.conf, such as the `vfio.conf` of many guides, therefore replaces blueVM's
  ids, in the initramfs too, because dracut copies every .conf file of /etc/modprobe.d. With a file that named only the
  audio function, the display function stayed on its host driver.
- **This can stop the host from starting.** An old vfio.conf that names a device which the host needs does nothing as
  long as nothing loads vfio-pci early. In a VM such a file named the emulated NVMe drive with the root file system: the
  system started. After the two files of `setup-vfio` were added, vfio-pci took the drive before udev started, the root
  device never appeared, and the graphics slot stayed on its host drivers. `module_blacklist=vfio_pci` made the system
  start again. In the Fedora kernel the NVMe driver is a module, so it can lose this race.
- On the kernel line `vfio-pci.ids=` without a value and `vfio_pci.ids=` with other ids kept both functions on their
  host drivers. The reference PC has neither such a file nor such an argument.
- Evidence: `review/out/vfio/two-ids.txt`, `nvme-old-file-*.txt`, `ids-empty.txt`, `ids-other.txt`,
  `modprobe.two-ids-files.txt` and `modprobe.all-directories.txt`; CONFIG_BLK_DEV_NVME=m in the config of kernel
  7.2.11-300; /etc/modprobe.d, /usr/lib/modprobe.d and /proc/cmdline of the reference PC.
- Design: `setup-vfio` must refuse while another file or the kernel command line sets ids for vfio-pci, and name the
  place. A function that is on its host driver after a restart can have this cause too.

### libvirt, the hook and SELinux

**F9.19 The prepare hook runs before libvirt touches or checks a PCI device.** (high)
- In qemu_process.c (v12.6.0) the prepare hook is called at line 6018, the host devices are prepared at 7866 and the
  start hook is called at 8384. The prepare hook also comes before the check for a hugetlbfs mount.
- If the hook refuses, the user sees the hook's text and libvirt has detached nothing.
- If the hook allows the start and an unmanaged device is on its host driver, libvirt says `Requested operation is not
  valid: Unmanaged PCI device <bdf> must be manually detached from the host`. `stopped` and `release end failed` follow,
  and the driver stays. This text is only in the error that the client gets, not in the journal.
- For an unmanaged device libvirt accepts vfio-pci and pciback, and any driver whose device has a vfio-dev directory. A
  device on pci-stub or without a driver is refused.
- Attaching a device to a running VM calls no hook.
- Evidence: `hook/container/transcripts/17a`, `17c`, `18`, `21b`, `22` and `25`; virpci.c:56-61 and 319-359;
  remote_daemon.c:86-117 (`hook/libvirt-src/`).
- Design: this order lets the guard protect the host, for blueVM VMs with an installed hook and not for hot-plug.

**F9.20 libvirt 12.6.0 ignores managed='no' on a disk of type nvme.** (high)
- The attribute is a three-state value (no = 2) that is passed on as a boolean, so "no" counts as true and libvirt takes
  the controller from its host driver. Without the attribute libvirt itself writes managed='yes'. Upstream's master
  branch passes the value in the same way.
- Shown with a made-up PCI tree: libvirt wrote the address to nvme/unbind and to drivers_probe. When the hook refused,
  it wrote nothing.
- Evidence: `hook/container/transcripts/25`; virhostdev.c:2231-2233, virnvme.c:64-77 and virenum.h:51-57
  (`hook/libvirt-src/05`, `06` and `15`).
- Design: "libvirt never detaches an unmanaged device" is true for `<hostdev>` only. The guard still protects a host
  disk, because it runs first (F9.19). Never try this with a real NVMe drive of the PC.

**F9.21 When `systemctl try-reload-or-restart virtqemud.service` works, and when it does not.** (high; systemd 262.2-1,
the reloads also with 262-3)
- It is enough for a first hook: exit 0, the same process, and the next VM start runs the hook. For a stopped daemon it
  does nothing and exits 0, and the daemon finds the hook when it starts.
- Right after the daemon has started its drivers are not ready and it ignores the reload. systemctl waits 45 s and exits
  1, and the hook is not found afterwards. Once a client connection has answered, a reload works at once.
- A reload 0.05 or 0.15 s after `virsh start` blocks that start: the VM fails after 30 s with `error from service:
  Timeout was reached`, and the reload ends at the same moment with exit 0. Without a hook this happened at 0.05 s but
  not at 0.12 s. In the review, where a start took 0.1 s, it happened at 0.01 and 0.02 s only.
- During a prepare hook of 20 or 60 s the reload fails after 45 s, and starts of other VMs wait. A restart during a long
  hook gives up after 30 s: the client loses its connection, the VM does not start, and the hook goes on alone.
- The reason is a circle. The reload takes the lock of every VM and waits for the one that is starting; that start waits
  for systemd to create the VM's scope; and systemd holds the scope back until the reload has ended, because the scope
  is ordered after the daemon's unit (both jobs are visible in `hook/vm/15b`). So a shorter hook does not save the
  reload.
- The sixth restart within 10 s leaves the unit and its socket `failed`, and no client can connect until
  `systemctl reset-failed` and a new start of the socket.
- libvirt shows a starting VM as `paused (starting up)`. While the prepare hook runs, that question and every list wait
  for its end: asked after 0.5 s, answered after 6.05 s with a hook of 6 s.
- Evidence: `hook/vm/03`, `03b`, `09`, `10`, `15`, `15b`, `16`, `17` and `21`; virsystemd.c:478-533
  (`hook/libvirt-src/09`), qemu_driver.c:991-1005 and virdomainobjlist.c:129-143 and 573-628 (v12.6.0);
  `review/out/s7/reload-races.txt`, `reload-race-steps.txt` and `starting-state.txt`.
- Design: connect to libvirt first, wait until no VM is starting, then reload, and retry once after a failure. Ask for
  the states with a deadline, and take no answer as "a VM is starting".

**F9.22 Removing a hook needs no reload, and a reload can do harm.** (high)
- libvirt looks for the file at every call, so a removed hook is gone at once.
- With a hanging hook another VM started in 0.7 s after the file was removed. With an additional reload that VM needed
  57.2 s, and the reload failed after 45.2 s. The review got the same with systemd 262-3; when the file was put back
  and the reload tried again, that failed too, and the first VM's start ended with an error after 90 s.
- Evidence: `hook/vm/21`; `hook/container/transcripts/11d`; `review/out/s7/hanging-hook.txt`.
- Design: `remove-hooks` must not depend on a reload.

**F9.23 A hook that is installed, updated or reloaded while VMs run does no harm.** (high)
- Tested with the hook of slice S6. Running VMs go on. A VM that was started without the hook ends with
  `no huge pages to give back`. The pages of a VM that was started with it come back, also after a reload or a restart
  of virtqemud.
- A hugetlbfs that is mounted while virtqemud runs is used only after a restart of virtqemud, not after a reload.
- Evidence: `hook/vm/05`, `11` and `24`.

**F9.24 SELinux: what is allowed and what is logged today.** (high)
- No rule lets virtqemud_t execute virt_hook_t. /sys/fs/selinux/access answers `a0053 ffffffff 0 ffffffff 1 1` for that
  question, where the last field says that the domain is permissive. The hook stays in virtqemud_t. root and a normal
  user get the same answers.
- Records of the hook: `execute` and `execute_no_trans` on its file with permissive=1, at the first use and again after
  the kernel has emptied its decision cache. `map` was never asked for. The pools in /sys/kernel/mm/hugepages cause no
  record; a write to compact_memory causes one.
- libvirt itself causes seven records about /proc/sys/net/ipv6/conf/all/disable_ipv6, with and without a hook.
- If root creates /run/bluevm/hugepages.lock before the hook does, the file is var_run_t, and the hook's opening for
  writing and its fchmod are logged. Files that the hook creates itself are virtqemud_var_run_t.
- Fedora Workstation shows no pop-up, because setroubleshoot is not part of it. To look:
  `sudo ausearch -m AVC -ts recent -c rpc-virtqemud -f bluevm`.
- Evidence: `hook/vm/01`, `05`, `06`, `07`, `12`, `18` and `20`; `hook/selinux/02` to `04` and `07`.
- Design: check #9 is a note on Fedora 45, never OK: the user can do nothing about Fedora's own policy.

**F9.25 If virtqemud_t became enforcing.** (high; shown in a disposable VM with an edited policy)
- Every VM start fails, also of VMs that are not blueVM's: `unexpected exit status 126: libvirt:  error : cannot execute
  binary /etc/libvirt/hooks/qemu.d/bluevm: Permission denied`. A restart of virtqemud ends the running VM and leaves its
  pages and its ledger behind. Removing the hook file repairs this.
- A hook that is a link to a root-owned 0755 file in /usr/libexec (bin_t) works in that state too. Only compact_memory
  is denied then.
- `semanage permissive -d virtqemud_t` does not work, because the statement is part of the policy's own virt module.
  What works, **only in a disposable VM and never on the PC**: `semodule -c -E virt`, delete the
  `(typepermissive virtqemud_t)` lines, `semodule -X 400 -i virt.cil`; back with `semodule -X 400 -r virt`.
- Evidence: `hook/vm/12`, `13`, `14` and `19`.

### Huge pages

**F9.26 How the pool counts.** (high; kernel 7.2.11, the same with 7.3.10)
- The sysfs file nr_hugepages reads as persistent plus surplus pages, and a write sets the persistent ones. Raising the
  pool first turns surplus pages into persistent ones and only then makes new pages, so the right target is nr plus the
  shortfall. /proc/sys/vm/nr_hugepages reads as persistent pages only.
- Available pages are free minus reserved. MemAvailable falls by 2048 kB for each 2 MiB page.
- A signal that arrives while the kernel makes pages ends the write early, and the write still reports success (13, 22,
  38 and 163 of 700 pages). Lowering has no such early end.
- The sysfs file refuses spaces, signs, an empty line and text with EINVAL.
- cgroup2 is mounted with memory_hugetlb_accounting, so the pages count towards the memory of the VM's cgroup. blueVM
  sets no limit there.
- The engine of slice S6 left the right pools and ledgers on the real kernel in every case: normal, existing pages,
  refusal and restore, release while pages are in use, two VMs, manual pages, overcommit and 1 GiB pages.
- Evidence: `misc/out/hugepages/in-use.txt`, `signal.txt`, `format.txt`, `*engine-*.txt` and `kernel-7.3.10-*.txt`;
  /proc/mounts of the reference PC.

### Privileges, locks and other tools

**F9.27 restorecon and modprobe are links to multi-call programs.** (high)
- /usr/bin/restorecon is a link to setfiles and /usr/bin/modprobe a link to kmod. Both programs decide by argv[0] what
  they do: setfiles called by its own name prints its usage text and exits 255, and `kmod -R` says `invalid option`.
- `hostrun.resolve_tool()` returns the target of the link, and the Runner then refuses it: `Refusing to run
  /usr/bin/setfiles: it is not an allowed tool.` So neither tool can run with the code of commit a47935c39, and the test
  fixtures hide it, because they create regular files. grubby, dracut, lsinitrd, rpm, systemctl and virtqemud are
  regular files.
- Evidence: `misc/out/tools/`; `misc/out/restorecon/labeler-as-written.txt` and `labeler-with-fix.txt`;
  `initramfs/hostrun.resolve_tool.on-f45-tools.txt`.
- Design: check the target of the link and both directories, but run the program under the tool's own name. This must be
  fixed before `setup-vfio`, `install-hooks` or any other writing command is tried.

**F9.28 What restorecon prints.** (high)
- `restorecon -n -v PATH`: `Would relabel PATH from A to B` with exit 0 for a wrong type, and nothing for a right one.
  Only the type counts; another SELinux user is neither reported nor changed.
- A missing path gives exit 255 and `<program as called>: open(PATH) failed: No such file or directory`.
- A customizable type, for example container_file_t, is never corrected without -F; -n -v then prints `PATH not reset as
  customized by admin to ...` with exit 0.
- Types: virt_hook_t for the hook, var_lib_t for /var/lib/bluevm, var_run_t for /run/bluevm and /run/bluevm/hugepages,
  var_log_t for the log.
- Evidence: `misc/out/restorecon/`; `hook/vm/22`.

**F9.29 Exit codes of systemctl.** (high)
- A unit that does not exist: `is-active` prints `inactive` with exit 4, `is-enabled` prints `not-found` with exit 4,
  and `try-reload-or-restart` gives exit 5. A known unit that is not running: `is-active` exit 3, and
  `try-reload-or-restart` does nothing with exit 0.
- `is-enabled` is also 0 for `static`, `alias` and `indirect` units. During a reload `is-active` prints `reloading` with
  exit 0. A failed reload gives exit 1 while the unit stays active.
- Evidence: `hook/vm/16` and `15b`; `misc/out/systemctl/summary.txt`.

**F9.30 What a user of pkexec meets.** (high; GNOME's own dialog was not seen)
- `auth_admin` asks for the password of a member of wheel. A wheel user types the own password, another user needs that
  of an administrator, and with an empty wheel group root is asked.
- A session without a seat, as over SSH, gets 127 at once without a prompt. sudo does not ask polkit, so it is the way
  to run `bluevm-host` there.
- PAM gives a helper that pkexec or sudo starts its own scope, /user.slice/user-0.slice/session-cN.scope. The helper ran
  to its end after the calling program had ended and after its whole unit had been stopped.
- Evidence: `misc/out/polkit/not-in-wheel.txt`, `empty-wheel.txt`, `no-seat.txt` and `helper-outlives-gui.txt`;
  `misc/out/logind/inhibit-through-sudo.txt`.

**F9.31 The rpm lock stops other programs; it does not make them wait.** (high)
- The lock file is /usr/lib/sysimage/rpm/.rpm.lock. Only a program with a terminal on stdin waits for it. Without one
  rpm, dnf, dnf5daemon (which GNOME Software uses) and PackageKit fail at once and install nothing.
- rpm itself holds the lock through all scriptlets and triggers of a transaction.
- Evidence: `misc/out/rpmlock/` and `misc/out/rpmlock-updates/`; rpm-6.1.0 lib/rpmlock.cc:135-146 and
  lib/transaction.cc:1808-1909.
- Design: tell the user that updates started in the meantime fail and have to be started again.

**F9.32 Package programs that run without changing anything.** (high)
- dnf5daemon-server does not leave by itself. On the reference PC it has run as long as GNOME Software, which uses a
  dnf5 plugin and not PackageKit. packagekitd leaves after 300 s without work.
- dnf-makecache.timer runs `dnf5 makecache` 10 to 70 minutes after the start and then every 3 to 4 hours. It took 6 s
  and took no rpm lock, but it looks like a busy package manager. So does a dnf that only waits for our own lock.
- Process names: dnf, dnf5 and yum all have the exe /usr/bin/dnf5; the daemons are `dnf5daemon-serv` and `packagekitd`.
  The same programs inside a container are visible too, with another PID and mount namespace.
- Evidence: `misc/out/rpmlock/running-*.txt`, `waiting-dnf-counts-as-busy.txt` and `idle-daemons.txt`;
  `misc/out/host/`; `review/out/minor/container-dracut-counts-as-busy.txt`.
- Design: for root the rpm lock decides whether packages are being changed, not the process list. A process with more
  than one number in the NSpid line of /proc/PID/status has a PID namespace of its own, as in a container, and does not
  count.

**F9.33 The logind block inhibitor works from pkexec, from sudo and from a service.** (high; container)
- The fd is not inheritable, and the inhibitor ends when it is closed. While it is held, `systemctl reboot` fails for
  root too: `Operation denied due to active block inhibitor`. Suspend could not be judged in the container.
- Evidence: `misc/out/logind/`.

**F9.34 systemd-tmpfiles and /run/bluevm.** (high)
- `systemd-tmpfiles --create` makes /run/bluevm (0755) and /run/bluevm/hugepages (0700), repairs owner and mode, and
  keeps the files in them. On a booted system an rpm trigger of systemd runs it when a package with such a file is
  installed, so no restart is needed. A link or a file in the way only gives a message, with exit 0.
- Evidence: `misc/out/tmpfiles/`; `rpm -q --filetriggers systemd`.
- Design: check that both are real directories of root before using them.

**F9.35 The updates of 22 Dec 2026 change none of this.** (high for what is named)
- The boot scripts of grub2 2.12-84, tuned 2.29.0-1 and dracut-config-rescue 111-5 are identical. dracut 111-5 differs
  only in its version string, the crypt generator and compiled helpers, which were not compared further. kernel 7.3.10,
  dnf5 5.4.10 and PackageKit 1.4.1 behaved the same. selinux-policy 45.34-1 has the same rules for the hook.
- libvirt 12.6.0-4 was not tried.
- Evidence: `grubby/build/pkgdiff.txt`; `initramfs/dracut.diff.111-4-to-111-5.txt`;
  `misc/out/hugepages/kernel-7.3.10-*.txt`; `misc/out/rpmlock-updates/`; `hook/selinux/05`.

### Rehearsals of the finished commands and of the application

On 23 Dec 2026 two agents ran the finished `bluevm-host` and the application in Fedora 45 VMs with SELinux enforcing and
Secure Boot on, one as the owner with the checklist of the design (section 14, parts A to F), one in the windows of
virt-manager. The card was an emulated PCI device with two functions behind an emulated AMD IOMMU, and a script stood in for
Windows. A second agent confirmed the findings about the application in another VM. Two more agents tried what can go
wrong with `setup-vfio`: power cuts, a full and a read-only /boot, removed kernels and odd configuration files (F9.44 to
F9.49). All this says nothing about the RTX, the monitor or GNOME.

**F9.37 The rescue entry dies with the kernel it was made from.** (high; VM)
- `/boot/vmlinuz-0-rescue-<machine-id>` is a copy of the kernel that was installed first, and its image works only with
  `/lib/modules/<that version>`. After dnf had removed that kernel (`installonly_limit`), the start of the rescue entry
  ended in emergency mode: `/boot/efi` is vfat, and the vfat module was gone. The root account is locked, so there is no
  login, and Enter only repeats it.
- With Fedora's limit of three kernels this comes with the third kernel update on a PC that has one kernel.
- The version is in the header of the file, which every user can read (`file /boot/vmlinuz-0-rescue-*`).
- A new one: remove `/boot/vmlinuz-0-rescue-*`, `/boot/initramfs-0-rescue-*.img` and the entry `*-0-rescue.conf`, then
  `kernel-install add` for the running kernel. 51-dracut-rescue.install then makes the three files. Tried as root and with
  sudo; 135 s on a busy PC, and the image of the running kernel is built again too. It needs no restart before it.
- `module_blacklist=vfio_pci`, typed at the normal entry, works all the same.
- Evidence: `owner.20261223-002225.txt` line 3938 to 3998; `screen2.png`, `screen3.png` of that run;
  `drills.20261222-214814.txt`, lines 9592 (drill K4) and 16564 (K6); `confirm-b.20261223-042040.txt` line 66.

**F9.38 Interrupt remapping can be off although the IOMMU groups are there.** (high; VM, and the kernel source)
- VFIO then refuses every device: "vfio_iommu_type1_attach_group: No interrupt remapping support" in the kernel log, and
  "failed to setup container ... Operation not permitted" from QEMU.
- The names of the interrupt chips in `/proc/interrupts` start with `IR-` only when remapping is on: 26 lines in the VM with
  kernel 7.2.13, none with 7.3.10, 43 on the reference PC with 7.2.11.
- Linux 7.3 looks for the I/O APIC of the southbridge by the PCI class of its device, an SMBus or an ISA bridge
  (drivers/iommu/amd/init.c, `check_sb_ioapic()`); 7.2 compared the device number 00:14.0. The emulated IOMMU has no PCI
  device there, so 7.3 switches remapping off in such a VM. The reference PC has its SMBus controller at 00:14.0 (class
  0c05) and its first I/O APIC serves the interrupts 0 to 23, so 7.3 should find it; only a start with 7.3 shows it.
- Evidence: `owner.20261222-214829.txt` lines 5802 to 5932; `owner.20261223-002225.txt` lines 4019 and 4055.

**F9.39 What a start does with the card, and who answers first.** (high; VM)
- After `setup-vfio` both functions were on vfio-pci at every normal start, with 7.2.11, 7.2.13 and 7.3.10, also from images
  that kernel-install made after `setup-vfio`. They stayed there after every stop, a forced power-off and a loss of power,
  and after 20 of 20 start and stop cycles.
- The hook answers before libvirt's own check, from virt-manager and from virsh. Without the hook, and when no driver holds
  the card, libvirt refuses with "Unmanaged PCI device ... must be manually detached from the host". No refusal changed a
  driver. A transient copy with managed='yes' left the card on vfio-pci under early binding.
- The healthy rescue entry gives function .0 to nouveau and .1 to vfio-pci; `BOOT_IMAGE=(hd0,gpt2)/vmlinuz-0-rescue-<id>`.

**F9.40 Times and sizes of early binding.** (medium: a busy PC, 4 CPUs in the VM)
- One image has 151 MB, its backup 144 to 177 MiB; `/var/lib/bluevm` has 294 MB with two kernels, and `/boot` 1.3 to 1.4 GiB
  free. `setup-vfio` took 80 to 257 s in all, `remove-vfio` 67 to 221 s; the undo of `remove-vfio` copies the backup back
  and takes seconds. The plan needs 7 to 38 s, and `check` as root 12 to 77 s, because lsinitrd reads the images.
- A rollback restores an image byte for byte. `remove-vfio` builds a new one with the same 3425 entries as the untouched one.

**F9.41 The hook, SELinux and libvirt.** (high; VM)
- Over all starts only `execute` and `execute_no_trans` of `virtqemud_t` on `virt_hook_t` were logged, all with
  `permissive=1`; nothing for `/run/bluevm`, the ledger or the pages. Booleans and permissive domains were the same before and
  after all of parts A to F.
- The reload of `install-hooks` is enough: an open virt-manager stays connected, and the next start runs the hook. A libvirt
  that was not running found the hook at its next start.
- `sudo ausearch` without a terminal (a script, a pipe, SSH) reads its input instead of the log and finds nothing, which looks
  like an all-clear; `--input-logs` is needed there.
- After the first start of a VM the ISO files in the owner's Downloads folder belong to `qemu:qemu` with the label
  `virt_content_t`, and stay so. The owner can still move and delete them.

**F9.42 pkexec and libvirt's password.** (high; VM)
- In an active local session pkexec shows blueVM's own message and asks again for every command; a wrong password gives exit
  127. Over SSH it refuses without asking, with 127 too.
- libvirt waits 30 s for the password. After that virt-manager and virsh say "error from service: Timeout was reached".

**F9.43 What the application leaves to libvirt.** (high; VM)
- Quitting virt-manager while a VM starts does not stop the start. After a loss of power while a VM runs nothing needs
  cleaning: no pages, no ledger, and the VM is shut off.
- Fedora's grub-boot-success.timer rewrites /boot/grub2/grubenv two minutes after a login (mode 0644 becomes 0600), which a
  comparison of files before and after has to know.
- `sudo dnf distro-sync virt-manager virt-manager-common` brings Fedora's packages back in one step.
- Evidence for F9.39 to F9.43: the transcripts of both runs, kept outside this repository (`transcripts/owner.*`,
  `transcripts/gui*`).

**F9.44 GRUB reads /boot without the journal.** (high for ext4; VM)
- An fsync of a file and of its directory is durable in the journal of ext4. The kernel replays the journal after a power
  cut; GRUB does not, and looks for the file where the directory and the inode on the disk still say.
- With one kernel, a reset right after a rollback started the replaced image once more (drill J1). With two kernels the
  default entry ended in a kernel panic, "VFS: Unable to mount root fs on unknown-block(0,0)", or waited without end at
  the logo, at every start, until another entry was started once, because the kernel replays the journal then (J3, J4, J5):
  the image that was copied second had got the inode and the first blocks of the one that was replaced first.
- 40 s and 60 s after the rollback a reset did no harm (J2, J1b). But in another VM GRUB still saw the old file 47 s and
  62 s after the rename, so no time is safe.
- `fsfreeze -f /boot; fsfreeze -u /boot` after the same rollback, and a reset at once: the default entry starts (J6). On
  ext4 `sync -f /boot`, a syncfs(), brings GRUB's view up to date at once as well, also with a reset right after it. xfs
  writes only its log then, so it needs the freeze (known from its source, not tried).
- grubby neither syncs nor freezes: `iommu=pt` was still there for one start after its rollback (J7).
- dracut knows it. On a booted system it runs `sync` for the new image and then `fsfreeze` twice, unless the image is on
  the root file system: "use fsfreeze only if we're not writing to /".
- Repeated on 23 December with blueVM's own freeze and thaw: a reset right after setup-vfio, its rollback, remove-vfio
  and the rollback of setup-iommu (one kernel), a reset right after the rollback with two kernels, and a power cut between
  the two images of a rollback. The default entry started each time, with the drivers and the kernel command line that
  belong to the last command. No freeze failed, and SELinux denied nothing.
- Evidence: `drills.20261222-214814.txt`, lines 3483 (J1), 3706 (J1b), 4868 (J3), 5264 (J4), 5552 (J5), 10576 (J6) and 16310
  (J7); `drills.20261223-033553.txt` from line 63; `confirm-b.20261223-050514.txt`; /usr/bin/dracut:3566-3610; the
  repetition in `boot-one-a.20261223-074019.txt` and `boot-two-a.20261223-080029.txt`.
- Design: freeze and thaw /boot after each image and after each grubby call, before anything else is written there.

**F9.45 What a change that is cut off leaves behind.** (high; VM, 63 trials with `setup-vfio`, `remove-vfio` and `rollback`)
- Ctrl-C, SIGTERM, SIGQUIT and a closed terminal while dracut works: exit 6, and everything is as before. The same signals
  during a rollback do not stop it: it finishes.
- `kill -9` with an orphaned dracut: the record stays open. Until dracut has ended `setup-vfio` gives exit 8 and `rollback`
  exit 11; after that the rollback gives 0, or 10 when dracut ended while it waited, and then 0 at the next try.
- A loss of power while `setup-vfio` builds an image is harmless, because dracut itself freezes and thaws `/boot`: the VM
  starts, `check` names the open record, and `rollback` undoes it. The images that blueVM put back itself were only
  synchronised: a cut soon after a rollback started the old image, and with two kernels ended in a kernel panic until another
  entry had been started once. Soon can be a minute: on a busy PC GRUB still saw the old file 47 and 62 seconds after the
  rename. After `sync -f /boot`, `sync` or a freeze it saw the new one at once (ext4), and a cut right after a rollback and
  `sync -f /boot` started the restored image.
- A full `/boot`, one that is mounted read-only or not mounted at all, configuration files that cannot be written, a file of
  somebody else at blueVM's place: refused or restored, never a half change.
- Root can use the reserved blocks of ext4. A rollback still worked with 61 MiB "available" in `df`, and failed only when
  the reserved part was used up as well.
- After `dnf remove` of the package the configuration, the state and the binding of the card stay. A new installation sees
  the history and can undo it. The manual commands of the guide bring two kernels back in about two minutes.

**F9.46 The ways back at the start of the computer.** (high; VM)
- `module_blacklist=vfio_pci`, typed once into the GRUB editor: function .0 is on nouveau, .1 on snd_hda_intel, no unit fails,
  `check` names the cause, and the next normal start is on vfio-pci again. It also works when the rescue entry is dead.
- From that start `rollback` works, from the rescue entry `remove-vfio`.
- Starting the rescue entry, or an entry with an edited line, changes neither `grubby --default-index` nor the default kernel.
- A dead rescue entry can be made again while early binding is off: its three files are removed, then
  `kernel-install add <version> /lib/modules/<version>/vmlinuz`, one to two and a half minutes. The image of the running
  kernel is built again too. Tried as root and with `sudo`; the new entry starts, also after early binding is on again.

**F9.47 Other programs while blueVM changes boot files.** (high; VM)
- dnf through a pipe fails at once with "Rpm transaction failed.", exit 1, and installs nothing. dnf on a terminal waits and
  then installs, and the image of a kernel that comes that way has the configuration. The other way round `setup-vfio` and
  `rollback` refuse with exit 8.
- `systemd-inhibit --list` shows `bluevm-host 0 root ... shutdown:sleep ... block`. Root's `systemctl reboot` and `shutdown -r now`
  answer "Operation denied due to active block inhibitor", and logind refuses the power key.
- Times: with one kernel `setup-vfio` took 94 s on a quiet PC, 27 s of it dracut; with two kernels 195 to 283 s on a busy one.
  `/var/tmp` held 323 MB of dracut's files at one look. `/boot` must have 1.2 times the size of the image plus 16 MiB free.
- Read on the reference PC as a normal user: its image has 161,915,391 bytes, the rescue image 274,724,947, and `/boot` (ext4,
  1946 MiB) has 1360 MiB free. By that formula `setup-vfio` needs about 201 MiB there.
- `menu_show_once=1` in grubenv (`sudo grub2-editenv - set menu_show_once=1`) shows the menu at the next start for a minute. After
  a start without a login (`boot_success=0`) it comes by itself for some seconds. F4 or F8, pressed again and again, opens it
  and it stays; Esc again and again ends at `grub>`, where `normal`, Enter and an arrow key bring it back.
- Evidence for F9.45 to F9.47: the transcripts of the drills and of the agent that repeated them, kept outside this
  repository (`transcripts/drills*`, `transcripts/confirm*`).

**F9.48 dracut leaves out what omit_drivers names, whatever needs it.** (high; VM)
- With `omit_drivers+=" vfio "` in a file of /etc/dracut.conf.d an image got vfio-pci, vfio-pci-core, iommufd, irqbypass and
  nouveau but not vfio, and dracut exited with 0. At the start vfio-pci failed with "Unknown symbol in module", and nouveau
  took the card.
- The line of vfio-pci in /lib/modules/<version>/modules.dep names what it needs: vfio-pci-core, vfio, iommufd and irqbypass
  with kernel 7.2.11.
- dracut turns every "-" of the list into "_" and takes each word as a regular expression for the whole name of a module.
  A word that force_drivers, add_drivers or drivers names too is not left out.
- With the check of all these modules, setup-vfio ended with exit 6, everything was restored, and the message named the
  file and the word; without the file it worked.
- Evidence: `confirm.20261223-042655.txt`; `drills.20261222-214814.txt` line 19074 (E3c); /usr/bin/dracut:2090-2102;
  `boot-omit-a.20261223-081010.txt`.
- Design: look for all of these modules in the image, and name the file with the word.

**F9.49 A full or read-only /boot.** (high; VM; the last point only from the kernel's source)
- Root can use the blocks that ext4 reserves. A rollback worked with 61 MiB "available" in `df` (drill D3) and failed only
  with 60 MiB left for root as well (D3c).
- Not all of them: ext4 also keeps 2 % of its clusters, at most 4096 (16 MiB), which no normal write gets, not even one of
  root. `f_bfree - f_bavail` counts these too. (From the kernel's source; the numbers of the owner's `/boot` fit: 30310
  blocks, of which 26214 are the 5 % for root, and `reserved_clusters` is 4096.) On btrfs, which reports no number of files,
  root cannot use the difference either.
- With /boot remounted read-only a rollback had removed both configuration files before it failed at the image, and the
  commands that it printed could not work either (D4).
- Since Linux 6.12 ext4 does not turn read-only after an error in a way that statvfs() shows; since 6.15 the mount options
  have the word `emergency_ro` then.
- With the look before the first change, a rollback and remove-vfio on a read-only /boot, and a rollback with 60 MiB left,
  were refused with exit 8, and both configuration files stayed.
- Evidence: `drills.20261222-214814.txt`, lines 7417 (D3), 15318 (D3c) and 11954 (D4); fs/ext4/super.c of Linux;
  `boot-one-a.20261223-074019.txt`.
- Design: look before the first change, count what root can use, and read the mount options.

**F9.50 What the reference PC showed.** (high; the PC itself, 23 December 2026: Ryzen 5 5500GT, RTX 3070 Ti, BIOS P4.00,
Fedora 45, kernel 7.2.11-300, libvirt 12.6.0, QEMU 11.1.2, packages of commit `6e12be666`)

- **Rescue entry** before any change: it starts, and the desktop comes up. After setup-vfio nobody has started it.
- **setup-vfio:** two new files in /etc, one image rebuilt, a backup of 154.4 MiB, exit 0, less than a minute in all. After
  the restart vfio-pci holds `.0` and `.1` from second 3.3 of the kernel's log, the RTX has no DRM node, and the picture
  stays on the integrated GPU. Interrupt remapping is on (41 lines with `IR-`).
- **install-hooks:** the reload of virtqemud was enough, and the first start ran the hook. The hook has the label
  `virt_hook_t`.
- **SELinux** over seven starts and seven stops: only `execute` and `execute_no_trans` of `virtqemud_t` on `virt_hook_t`, all with
  `permissive=1`, as in F9.24. The mode stayed enforcing, Secure Boot on, the lockdown `integrity`.
- **Huge pages:** 8192 pages of 2 MiB were there in every start, on a desktop in use with about 26 GiB available, and
  `virsh start` took 2 to 3 seconds with them. After every stop the pool was 0 and no ledger was left.
- **Huge pages after heavy use:** after half an hour of test runs and test VMs on the PC the hook refused two starts as too
  fragmented. It had got 1543 and then 4411 of 8192 pages, each time with one compaction. The third start, about a minute
  after the first, got all of them. So every round gains, and one compaction is too few (finding MEM-2 in PROGRESS).
  Each write to `compact_memory` left one AVC with `permissive=1`, as in F9.24.
- **The card** with an installed Windows and the NVIDIA driver 32.0.16.1088: after seven of seven clean stops both functions
  were on vfio-pci, and the kernel logged only the lines "resetting", "reset done" and "enabling device".
- **Windows and the power button:** at the lock screen, with nobody signed in, Windows 11 26H2 (build 26300) ignored the ACPI
  power button of `virsh shutdown` ten times in five minutes. With a channel `org.qemu.guest_agent.0` and the guest agent
  that `virtio-win-guest-tools.exe` (0.1.302) installs, the agent was connected 14 to 25 s after the start, and one
  `virsh shutdown` ended Windows in 12 to 28 s, five times out of five, at the same lock screen.
- Evidence: the outputs of the window of 23 December 2026, kept outside the repository; the owner's screenshots for Windows.

### What stays open

- **Needs root or a restart on the reference PC:** its real boot entries, grubenv and grub.cfg, unified kernel images,
  the rescue entry with its kernel version, the images in /boot, the hooks/ directory, unit states, journal and audit
  log.
- **Needs the RTX:** the rescue entry and the escape at the GRUB menu after setup-vfio, sound from the iGPU, 13 more start
  and stop cycles (7 of 20 are done, F9.50), a refused start, and a copy of a VM with managed='yes'.
- **Needs a desktop in daily use:** 12288 huge pages after long uptime with PSI, zram and oomd events; which program
  holds the nouveau node; GNOME's password dialog; a logout while the helper works.
- **Not checked by anyone yet:** SELinux labels of the boot files after grubby; suspend while the inhibitor is held;
  more than one NUMA node; ostree and a real run of sdubby; BIOS starts, and /boot on btrfs or xfs; a power cut in the
  middle of a grubby call, and one of a real disk, which can lose more than the disk of a VM; package scripts of a
  libvirt or selinux-policy update; a guest that shuts itself down, and migration.

---------------------------------------------------------------------------------------------------

## Open questions (need the reference hardware or an owner decision)

Updated on 22 Dec 2026. The numbers are the old ones, so that references to them stay valid.

1. **Mostly answered.** Is nouveau in the F45 initramfs, and does plymouthd.defaults set UseSimpledrm? nouveau is in an
   image built for the devices of the reference PC, and UseSimpledrm is not set (F3.6). `softdep` and `force_drivers`
   are each enough in the normal case (F9.12). Still open: the images in /boot of the PC itself
   (`sudo lsinitrd | grep -E 'nouveau|vfio'`).
2. **Open.** Does GNOME Shell (and F45's kmscon) open the nouveau DRM node of the RTX 3070 Ti, and does
   managed='yes' detach/reattach survive 20 cycles? The design has chosen early vfio-pci binding, which works with the
   real card (F9.50). Of the 20 cycles with it, 7 are done.
3. **Answered.** The libvirt system stack comes with a clean F45 Workstation, and virtqemud.service and its sockets are
   enabled (F8.1, F8.2).
4. **Answered in a VM with the same policy package.** /etc/libvirt/hooks/qemu.d/bluevm gets virt_hook_t, virtqemud_t is
   permissive, and the hook causes records for its own start, none for the pools in /sys/kernel/mm/hugepages (F4.10,
   F9.24). The PC showed the same after its first real starts (F9.50).
5. **Answered.** /etc/kernel/cmdline exists after a clean F45 install and is world-readable; /boot/loader/entries is
   0700 (F2.5). Where the file is missing, grubby seeds it from the last entry (F2.1).
6. **Owner decision.** Support or refuse systemd-boot (sdubby), UKI and ostree installs? Refusing is the safe default.
   sdubby is recognised by the package that owns /usr/bin/grubby (F2.7); ostree and UKI were not checked.
7. **Open.** How fast and how reliable is runtime allocation of 12288 x 2 MiB pages after long uptime on 32 GB? In small
   VMs one compaction plus one retry is enough, because more rounds add nothing, but how much it helps varies widely
   (F5.4). Should "mode terjamin" use hugetlb_cma or boot-time 1G pages? Both work in a VM (F5.5); owner decision.
8. **Mostly answered.** Does the ASRock B550 Pro4 "IOMMU: Auto" setting expose IVRS, or must it be "Enabled"? With
   "Enabled" it does; with the earlier, unrecorded value it did not (F1.8).
9. **Answered by the design.** Every host-modifying call prompts (`auth_admin`), and polkit then keeps nothing between
   calls (F6.6). The owner can still choose otherwise.
10. **Open, new.** Which SELinux labels do /etc/default/grub, the boot entries and /etc/kernel/cmdline have after a
    grubby call? The VM of the grubby tests had no policy.
11. **Open, new.** What do the root-only boot files of the reference PC hold: the entries (with or without
    `$tuned_params`), grubenv (`menu_auto_hide`, `saved_entry`), a rescue entry with its kernel version, and any
    unified kernel image?
