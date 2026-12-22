> **Catatan untuk pembaca (21 Desember 2026).** Ini kumpulan fakta platform (kernel, libvirt, Fedora, polkit, SELinux) yang dipakai [rancangan Fase 4](FASE4-BLUEVM-HOST.md). Fakta dikumpulkan dari sumber primer pada 20 Desember 2026 dan ditulis dalam bahasa Inggris. Tingkat keyakinan tiap fakta tertulis di sampingnya. Belum ada yang dicek di hardware acuan.

# Phase 4 platform facts (bluevm-host, polkit, libvirt hook, hugepages)

Collected 2026-12-20 from primary sources (kernel docs/source, libvirt docs/source, Fedora/CentOS
Stream dist-git, dracut-ng, polkit, systemd, selinux-policy, man7). Confidence: **high** = official or
primary source (or two independent reliable ones); **medium** = one secondary source, a source for a
sibling distro (CentOS Stream for Fedora), or an inference from primary sources; **low** = unverified.

Access notes: docs.fedoraproject.org, src.fedoraproject.org, forge.fedoraproject.org, wiki.archlinux.org
and docs.redhat.com blocked automated fetching (Anubis/403). Fedora dist-git content was therefore taken
from the CentOS Stream c10s mirrors on gitlab.com (same packaging lineage), and Fedora 45 package
versions from packages.fedoraproject.org. Nothing here was checked on the reference hardware.

Fedora 45 versions (packages.fedoraproject.org, high): kernel 7.2.11-300.fc45 (GA), libvirt 12.6.0-2.fc45,
qemu-system-x86-core 11.1.2-1.fc45, virt-install 5.1.0-5.fc45, grubby 8.40-91.fc45 (/usr/bin/grubby),
driverctl 0.121-3.fc45, gnome-boxes 50.0-8.fc45, sdubby 1.0-15.fc45.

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
- `iommu=pt` is "Use passthrough mode by default (Equivalent to iommu.passthrough=1)".
- When unset, `iommu.passthrough` falls back to CONFIG_IOMMU_DEFAULT_PASSTHROUGH. The Kconfig help says
  passthrough devices "are identity-mapped, giving them unrestricted access to memory".
- The Kconfig choice "IOMMU default domain type" defaults to `IOMMU_DEFAULT_DMA_LAZY if X86`
  (translated, lazy flush). Fedora/ark sets `# CONFIG_IOMMU_DEFAULT_PASSTHROUGH is not set`.
- Proxmox describes `iommu=pt` as optional: "enabling this mode might increase performance".
- VFIO-assigned devices get their own domain, so passthrough mode only changes the host's DMA-API
  devices. That last point is inferred and medium confidence.
- Sources: kernel-parameters (above), https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/Kconfig ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_IOMMU_DEFAULT_PASSTHROUGH ,
  https://pve.proxmox.com/wiki/PCI(e)_Passthrough
- Design: do not add `iommu=pt` by default. If it is offered, state the trade-off: some host DMA
  performance against weaker DMA isolation for host devices.

**F1.4 The default-domain type of each group is visible at runtime.** (high)
- `/sys/kernel/iommu_groups/<grp>/type` exists since v5.11. It shows `DMA`, `DMA-FQ` (lazy), `identity`
  (passthrough) or `auto`. Writing it is only allowed when the group's devices are unbound.
- Source: https://raw.githubusercontent.com/torvalds/linux/master/Documentation/ABI/testing/sysfs-kernel-iommu_groups
- Design: `check` can report whether iommu=pt is in effect without parsing /proc/cmdline. Expected
  Fedora default on x86 is DMA-FQ (medium, from the Kconfig default).

**F1.5 Intel: upstream enables VT-d by default, Fedora does not.** (high)
- Upstream `INTEL_IOMMU_DEFAULT_ON` has `default y`.
- Fedora/RHEL kernel-ark (os-build, used to generate Fedora configs) has
  `# CONFIG_INTEL_IOMMU_DEFAULT_ON is not set` in redhat/configs/common/generic/x86. There is no Fedora
  override, and the file has existed since the 2019 import. Fedora already disabled Intel IOMMU by
  default in kernel-3.1.5-7 (2011).
- Proxmox (Ubuntu-based kernel) says "With recent kernels (6.8 or newer), this is also true for Intel CPUs".
  That does not hold for Fedora.
- Sources: https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/intel/Kconfig ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/x86/CONFIG_INTEL_IOMMU_DEFAULT_ON ,
  https://gitlab.com/api/v4/projects/cki-project%2Fkernel-ark/repository/commits?path=redhat/configs/common/generic/x86/CONFIG_INTEL_IOMMU_DEFAULT_ON&ref_name=os-build ,
  https://lists.fedoraproject.org/pipermail/kernel/2011-December/003541.html , https://pve.proxmox.com/wiki/PCI(e)_Passthrough
- Design: on Fedora Intel hosts, `setup-iommu` adds `intel_iommu=on` when the DMAR table is present and
  iommu_groups is empty. Decide from runtime state, never from assumed distro defaults.

**F1.6 IOMMU state can be read without dmesg.** (high)
- `/sys/kernel/iommu_groups/` holds one subdirectory per group (ABI since v3.5). An empty directory means
  no IOMMU is active.
- `/sys/class/iommu/<iommu>/` is registered by the driver: AMD uses the name `ivhd%d`
  (iommu_device_sysfs_add in amd/init.c), Intel uses `dmar%d` (intel/dmar.c).
- `/sys/bus/pci/devices/<bdf>/iommu` and `.../iommu_group` are symlinks.
- If `/sys/firmware/acpi/tables/IVRS` (AMD) or `DMAR` (Intel) is missing, the firmware does not expose an
  IOMMU (off in BIOS or unsupported). This is the same test virt-host-validate uses.
- `/proc/cmdline` holds the current arguments and is world-readable.
- Sources: sysfs-kernel-iommu_groups (above),
  https://raw.githubusercontent.com/torvalds/linux/master/Documentation/ABI/testing/sysfs-class-iommu ,
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/amd/init.c ,
  https://raw.githubusercontent.com/torvalds/linux/master/drivers/iommu/intel/dmar.c , virt-host-validate (F1.2)
- Design: hostcheck already counts iommu_groups. Adding the IVRS/DMAR existence test separates
  "enable it in BIOS" from "needs a kernel argument". Existence tests on the ACPI table directory work
  unprivileged; the table files themselves are root-only (medium).

**F1.7 Unprivileged dmesg is blocked on Fedora.** (config high; journal ACL medium)
- kernel-ark has `CONFIG_SECURITY_DMESG_RESTRICT=y` since commit a595538c (2024-02-07, "Turn on
  SECURITY_DMESG_RESTRICT"). This sets kernel.dmesg_restrict=1 by default; it can be changed at runtime.
- systemd tmpfiles grants `group:wheel:r-x` and `group:adm:r-x` ACLs on the journal directories, so admin
  users can run `journalctl -k` without root.
- Sources: https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_SECURITY_DMESG_RESTRICT ,
  https://gitlab.com/api/v4/projects/cki-project%2Fkernel-ark/repository/commits?path=redhat/configs/common/generic/CONFIG_SECURITY_DMESG_RESTRICT&ref_name=os-build ,
  https://raw.githubusercontent.com/systemd/systemd/main/tmpfiles.d/systemd.conf.in
- Design: the GUI Host Check must not depend on dmesg. `bluevm-host check`, running as root, may read
  the kernel log for extra hints such as "AMD-Vi: Unknown option".

**F1.8 BIOS setting caveat.** (medium)
- Proxmox: "IOMMU or VT-d: Set to 'Enabled' or equivalent, often 'Auto' is not the same."
- Source: https://pve.proxmox.com/wiki/PCI_Passthrough
- Design: guidance text for the ASRock "IOMMU" option. The IVRS check in F1.6 detects the outcome.

## 2. Fedora 45 kernel command line management

**F2.1 What `grubby --update-kernel=ALL --args/--remove-args` changes.** (high; exact F45 script text medium)
- Fedora's grubby is the grubby-bls shell script installed as /usr/bin/grubby (grubby-8.40-91.fc45).
- For each matched BLS entry it rewrites the `options` line. It skips entries whose options use
  `$kernelopts` (those take their arguments from grubenv).
- When the target is `ALL` and args were given, it also:
  - rewrites `GRUB_CMDLINE_LINUX` in /etc/default/grub, only on grub2 and only without `--no-etc-grub-update`;
  - updates `kernelopts` in grubenv, but only if it was already set;
  - updates /etc/kernel/cmdline. If that file is missing it is first seeded from the newest entry's args.
- Changelog (shared Fedora/CentOS history): "Make grubby to also update GRUB_CMDLINE_LINUX in
  /etc/default/grub" (8.40-41, 2020); "Additionally write to /etc/kernel/cmdline" and "Handle updating
  /etc/kernel/cmdline" (8.40-60/-64, 2022). Fedora 45 ships the later 8.40-91.
- Sources: https://gitlab.com/redhat/centos-stream/rpms/grubby/-/raw/c10s/grubby-bls ,
  https://gitlab.com/redhat/centos-stream/rpms/grubby/-/raw/c10s/grubby.spec ,
  https://packages.fedoraproject.org/pkgs/grubby/grubby/fedora-45.html , https://fedoraproject.org/wiki/GRUB_2
- Design: use grubby with `--update-kernel=ALL` and do not edit these files directly. Back up all three
  artefacts: the BLS options of every entry, /etc/kernel/cmdline, and GRUB_CMDLINE_LINUX.

**F2.2 `update_args()` semantics: `--args` silently replaces an existing value.** (high)
- Removing a bare key removes every occurrence, whether written as `key` or `key=value`.
- Removing `key=value` removes only the first exact match.
- Adding `key=value` first removes all existing occurrences of that key, then appends the new argument at
  the end. Removal runs before addition.
- Source: grubby-bls (F2.1)
- Design: before adding an argument, detect whether the key already exists with a different value. Record
  the old value so rollback can restore it. Rollback is "remove what we added and re-add what we
  replaced", not just remove.

**F2.3 Where a newly installed kernel gets its command line.** (medium-high)
- The kernel-install plugin 20-grub.install builds the new entry's options from:
  1. /etc/kernel/cmdline, if present;
  2. else /usr/lib/kernel/cmdline;
  3. else /proc/cmdline, minus `BOOT_IMAGE=`/`initrd=`.
- It runs `grub2-mkconfig -o /etc/grub2.cfg` if /etc/kernel/cmdline is older than /etc/default/grub
  (`-ot` test).
- The entry is written to /boot/loader/entries/<machine-id>-<kver>.conf. The directory is created with
  `mkdir -m 0700 -p` if missing.
- grub2 2.06-46: "Populate /etc/kernel/cmdline during mkconfig".
- Sources: https://gitlab.com/redhat/centos-stream/rpms/grub2/-/raw/c10s/20-grub.install ,
  https://gitlab.com/redhat/centos-stream/rpms/grub2/-/raw/c10s/grub2.spec
- Design: a kernel installed between apply and rollback inherits the blueVM arguments. Roll back with
  `--update-kernel=ALL` plus /etc/kernel/cmdline, not by restoring old entry files. Also, writing
  /etc/default/grub after /etc/kernel/cmdline would trigger a grub2-mkconfig on the next kernel install;
  grubby writes them in the safe order.

**F2.4 `grub2-mkconfig` is not needed after grubby.** (medium)
- With GRUB_ENABLE_BLSCFG=true, grub2-mkconfig does not rewrite BLS options unless `--update-bls-cmdline`
  is given (grub2 patch "grub-mkconfig dont overwrite BLS cmdline if BLSCFG"; RHEL 10 docs).
- On F34+ UEFI, /boot/efi/EFI/fedora/grub.cfg "is a small stub file that merely forwards to
  /boot/grub2/grub.cfg"; the Fedora wiki says "Refrain from using grub2-mkconfig -o /boot/efi/EFI/fedora/grub.cfg".
- Sources: https://git.almalinux.org/rpms/grub2/src/branch/c9s/0327-grub-mkconfig-dont-overwrite-BLS-cmdline-if-BLSCFG.patch ,
  https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/10/html/managing_monitoring_and_updating_the_kernel/configuring-kernel-command-line-parameters ,
  https://fedoraproject.org/wiki/GRUB_2
- Design: bluevm-host should not run grub2-mkconfig.

**F2.5 Reading back the current and next-boot command line.** (format high; permissions medium)
- Current boot: /proc/cmdline.
- Next boot: `grubby --info=DEFAULT` (or `--info=ALL`, `--info=<index|/boot/vmlinuz-...|TITLE=...>`) and
  `grubby --default-kernel` / `--default-index`.
- `--info` output keys: `index=N`, `kernel="..."`, `args="..."`, `root="..."` (only if root= is present),
  `initrd="..."`, `title="..."`, `id="..."`.
- BLS entries live in a directory that 20-grub.install creates with mode 0700, so reading them needs root.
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

**F2.7 systemd-boot systems may have a different `grubby`.** (medium-low)
- Fedora 45 ships sdubby, which installs its own /usr/bin/grubby plus updateloaderentries,
  /boot/efi/loader/loader.conf and /etc/kernel/install.conf.
- Source: https://packages.fedoraproject.org/pkgs/sdubby/sdubby/fedora-45.html
- Design: confirm grub2+BLS (for example `rpm -qf /usr/bin/grubby` = grubby) before acting; refuse
  other bootloaders at first.

**F2.8 /usr/sbin is merged into /usr/bin since Fedora 42.** (high)
- "/usr/sbin directory becomes a symlink to bin"; old paths keep working; the default PATH holds /usr/bin.
- Source: https://fedoraproject.org/wiki/Changes/Unify_bin_and_sbin
- Design: call tools by absolute /usr/bin paths, or resolve them with a fixed PATH.

## 3. VFIO binding options for a GPU dedicated to the VM

**F3.1 libvirt `managed='yes'`.** (high)
- "when managed is 'yes' it is detached from the host before being passed on to the guest and
  reattached to the host after the guest exits". With `managed='no'` the user must call
  virNodeDeviceDetachFlags (`virsh nodedev-detach`) before start and reattach after.
- libvirt loads the stub module itself (`virKModLoad`), writes `driver_override`, then unbinds the
  current driver through `driver/unbind` (virpci.c).
- Sources: https://libvirt.org/formatdomain.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virpci.c
- Design: the ARSITEKTUR flow needs no host configuration for binding. The risk is runtime unbinding from
  nouveau (F3.3).

**F3.2 Early-binding mechanisms.** (high)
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
- The `DRM_NOUVEAU_GSP_DEFAULT` Kconfig is gone from upstream (patch series "Remove
  DRM_NOUVEAU_GSP_DEFAULT config", 2025). The old path remains available with `nouveau.config=NvGspRm=0`.
- Fedora/ark: `CONFIG_DRM_NOUVEAU=m`, `# CONFIG_NOVA_CORE is not set`.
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

**F3.6 Whether nouveau is in the F45 initramfs depends on Plymouth's simpledrm setting.** (medium)
- Fedora 42 made Plymouth "use the simpledrm kernel mode setting (kms) device by default".
- dracut 45plymouth `depends()` returns `simpledrm` when UseSimpledrm>=1 in /etc/plymouth/plymouthd.conf
  or /usr/share/plymouth/plymouthd.defaults; otherwise it returns `drm`.
- 45drm in hostonly mode installs DRM modules matching the modaliases of present PCI/platform devices,
  which would include nouveau for the NVIDIA card.
- Sources: https://www.fedoraproject.org/wiki/Changes/PlymouthUseSimpledrm ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/modules.d/45plymouth/module-setup.sh ,
  https://raw.githubusercontent.com/dracut-ng/dracut-ng/main/modules.d/45drm/module-setup.sh
- Design: do not rely on nouveau being absent from (or present in) the initramfs. The `force_drivers`
  path works in both cases. Check with `lsinitrd` on hardware.

**F3.7 Rolling back early binding.** (medium, inferred from F3.2)
- Remove the kernel arguments with grubby (F2.2), delete the blueVM modprobe.d and dracut.conf.d files,
  run `dracut -f --regenerate-all`, then reboot. For driverctl, use `driverctl unset-override <bdf>`.
- The host does not use the NVIDIA GPU (iGPU drives the display, no NVIDIA driver), so a failed or
  partial early bind leaves the GPU unavailable to the host but the host still boots normally.
- Design: setup-vfio, if added, records every created file and every regenerated initramfs kver for
  rollback.

## 4. libvirt hooks

**F4.1 Location and the qemu.d directory.** (high)
- "In Linux distributions such as Fedora and RHEL, this is /etc/libvirt/hooks/".
- "Since 6.5.0, you can also place several hook scripts in the directory /etc/libvirt/hooks/qemu.d/.
  They are executed in alphabetical order after main script."
- The script "must have its execute bit set (e.g. chmod o+rx qemu)". F45 ships libvirt 12.6.0.
- Source: https://libvirt.org/hooks.html

**F4.2 Arguments and operations.** (high)
- Arguments: object name (domain name), operation, sub-operation, extra argument; '-' when unused.
- QEMU operations: `prepare begin -`, `start begin -`, `started begin -`, `stopped end -`,
  `release end <shutoff-reason>` (the reason is passed "since 10.5.0; before that '-' was passed"),
  `migrate begin`, `restore begin`, `reconnect begin`, `attach begin`.
- Possible reasons include `failed` and `shutdown`.
- "The guest hook scripts ... are also given the full XML description for the domain on their stdin."
- virhook.c tables: QemuOp = start, stopped, prepare, release, migrate, started, reconnect, attach,
  restore; Subop = -, begin, end.
- Sources: https://libvirt.org/hooks.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virhook.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu_process.c

**F4.3 Exit-status semantics.** (high)
- prepare and start: "if any location fails, the guest is not started".
- qemu.d: "In case any script returns failure common process will be aborted, but all scripts from the
  directory will are executed" [sic].
- stopped and release: return values are ignored, "we can't stop the operation even if the script
  raised an error".
- reconnect: "If the script fails, the existing QEMU process will be killed off". In
  qemuProcessReconnect, `if (hookret < 0) goto error;` leads to qemuProcessStop.
- migrate and restore: the script is a filter. Its stdout is passed to the next script; empty output
  leaves the XML unchanged.
- Sources: https://libvirt.org/hooks.html , qemu_process.c (above)
- Design: the hook must exit 0 for every operation it does not handle, especially `reconnect`, and must
  never write to stdout. Errors go to stderr.

**F4.4 A failed prepare hook is followed by stopped/release hooks.** (high, from source)
- qemuProcessInit assigns `vm->def->id` before running the prepare hook. On failure it does
  `goto stop`, which calls `qemuProcessStop(vm, VIR_DOMAIN_SHUTOFF_FAILED, ...)`.
- qemuProcessStop runs the `stopped end` hook and then the `release end` hook with reason `failed`.
- Source: https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu_process.c
- Design: the release path must undo only what prepare recorded (for example a per-domain-UUID state
  file holding the pages actually added) and must be idempotent. A failed prepare must not cause release
  to free pages that existed before.

**F4.5 Error reporting.** (high)
- "Exit 0: the libvirt daemon regards this as successful and performs no logging of it." On non-zero exit
  it "logs its return code, and additionally logs anything on stderr".
- virCommandRun captures stdout/stderr itself, and virCommandWait builds the error
  `"Child process (%1$s) unexpected %2$s%3$s%4$s"`, appending `: <stderr>`. virhook reports it as
  VIR_ERR_HOOK_SCRIPT_FAILED, so the client (virt-manager) sees the stderr text.
- Sources: https://libvirt.org/hooks.html , https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/vircommand.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/util/virhook.c
- Design: write one short, actionable stderr line (for example pages requested/obtained and the
  suggested fix). It will be in English because of LC_ALL=C (F4.6).

**F4.6 Hook environment.** (high)
- virCommandAddEnvPassCommon sets `LC_ALL=C` and passes through only LD_PRELOAD, LD_LIBRARY_PATH,
  DYLD_*, PATH, HOME, USER, LOGNAME and TMPDIR. The hook runs as root.
- Source: vircommand.c (above)
- Design: messages are not localized. The hook must not depend on the user environment; use absolute
  paths.

**F4.7 Hooks must never call libvirt.** (high)
- "A hook script must not call back into libvirt, as the libvirt daemon is already waiting for the
  script to exit. A deadlock is likely to occur."
- Source: https://libvirt.org/hooks.html
- Design: no virsh and no `import libvirt` in the hook. Read the domain name from argv and the
  `<metadata>` from the stdin XML only.

**F4.8 Script discovery and reload.** (docs high, code high)
- Docs: a script added while the daemon runs "won't be used until the libvirt daemon next starts".
- Code: virHookInitialize() runs at daemon start, lazily (`virHooksFound == -1`), and again on daemon
  RELOAD/SHUTDOWN ("this is being reset on SIGHUP"). The daemon's SIGHUP handler calls the RELOAD
  hook path.
- virtd.service.in: `Type=notify-reload`, `ExecReload=/bin/kill -HUP $MAINPID`,
  `Environment=..._ARGS="--timeout 120"`. The daemon exits when idle and socket activation restarts it;
  while domains run it holds an inhibitor.
- Non-executable files in qemu.d are skipped. Executable files are run with no name filtering, sorted
  with strcmp, so executable temp or backup files would run.
- Sources: https://libvirt.org/hooks.html , virhook.c (above),
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/remote/remote_daemon.c ,
  https://gitlab.com/libvirt/libvirt/-/raw/master/src/virtd.service.in
- Design: after `install-hooks`, run `systemctl try-reload-or-restart virtqemud.service`. Running VMs are
  unaffected (KillMode=process), and a restart triggers `reconnect` (see F4.3). Never leave an executable
  temp or backup file inside qemu.d: create the temp file in /etc/libvirt/hooks/ (only the files named
  after drivers there are executed) or keep it 0600 until the rename.

**F4.9 The hooks directory is not shipped by the libvirt package.** (medium)
- upstream libvirt.spec.in and src/meson.build contain no `hooks` entry.
- Source: https://gitlab.com/libvirt/libvirt/-/raw/master/libvirt.spec.in
- Design: `install-hooks` creates /etc/libvirt/hooks and qemu.d (root:root 0755) and records which
  directories it created, so rollback can remove them only if empty.

**F4.10 SELinux label and domain for hooks on Fedora 45.** (policy text high; runtime effect medium)
- File context: `/etc/libvirt/hooks(/.*)?  system_u:object_r:virt_hook_t:s0`. This is more specific
  than `/etc/libvirt/.*/.*` (virt_etc_rw_t), so restorecon gives `virt_hook_t`.
- virt.te declares `type virt_hook_t, virt_file_type;`, `type virt_hook_unconfined_t;`, and
  `gen_tunable(virt_hooks_unconfined, false)`. The only domain transition defined is
  `domtrans_pattern(virtnetworkd_t, virt_hook_t, virt_hook_unconfined_t)`, under that tunable. There is
  no `virt_hook_*_exec_t` type.
- Both the f45 and rawhide branches contain `permissive virtqemud_t;`. So the qemu hook runs in
  virtqemud_t (no transition) and anything it does is logged as AVC, not denied.
- Sources: https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/contrib/virt.fc ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/contrib/virt.te ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/f45/policy/modules/contrib/virt.te
- Design: no custom SELinux module and no permissive switch needed. Run restorecon on hook files and
  watch for AVCs (`ausearch -m AVC`) in hardware tests. If Fedora later makes virtqemud_t enforcing,
  writes to /proc/sys/vm and /sys/kernel/mm may need policy (open question).

## 5. Hugepages

**F5.1 Interfaces.** (high)
- /proc/sys/vm/nr_hugepages controls the default-size pool.
- /sys/kernel/mm/hugepages/hugepages-<size>kB/ contains nr_hugepages, nr_hugepages_mempolicy,
  nr_overcommit_hugepages, free_hugepages, resv_hugepages and surplus_hugepages.
- Per NUMA node: /sys/devices/system/node/node*/hugepages/hugepages-<size>kB/{nr_hugepages,
  free_hugepages, surplus_hugepages}.
- /proc/meminfo has HugePages_Total, HugePages_Free, HugePages_Rsvd and HugePages_Surp.
- Source: https://www.kernel.org/doc/html/latest/admin-guide/mm/hugetlbpage.html

**F5.2 Allocation may be partial; always read the result back.** (high)
- "The success or failure of huge page allocation depends on the amount of physically contiguous
  memory". Administrators should "verify the number of huge pages actually allocated by checking the
  sysctl or meminfo".
- The pool allocator uses `__GFP_RETRY_MAYFAIL` (alloc_buddy_frozen_folio). Such allocations "may fail,
  but only when there is genuinely little unused memory" and "do not directly trigger the OOM killer";
  their failure "indicates" OOM is likely soon.
- Sources: hugetlbpage (above), https://raw.githubusercontent.com/torvalds/linux/master/mm/hugetlb.c ,
  https://raw.githubusercontent.com/torvalds/linux/master/include/linux/gfp_types.h
- Design: the hook writes the target count, reads nr_hugepages/free_hugepages back, and on shortfall
  restores the previous value and fails prepare.

**F5.3 Freeing.** (high)
- Lowering nr_hugepages returns free pages immediately. In-use pages are converted "to surplus huge
  pages" and freed when released.
- Source: hugetlbpage (above)
- Design: at `release end` QEMU has exited, so writing back the pre-VM count frees the pages.

**F5.4 Compaction.** (high)
- `compact_memory` is "Available only when CONFIG_COMPACTION is set" (Fedora: =y). Writing 1 compacts
  all zones.
- `compaction_proactiveness` defaults to 20.
- `drop_caches`: "use outside of a testing or debugging environment is not recommended".
- Sources: https://www.kernel.org/doc/html/latest/admin-guide/sysctl/vm.html ,
  https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/CONFIG_COMPACTION
- Design: compact once and retry once, as ARSITEKTUR plans. Do not drop caches.

**F5.5 1 GiB pages at runtime are best-effort.** (medium-high)
- Runtime gigantic allocation exists when CONFIG_ARCH_HAS_GIGANTIC_PAGE and CONFIG_CONTIG_ALLOC are set.
  alloc_gigantic_frozen_folio tries the hugetlb CMA area first, then alloc_contig.
- Fedora x86: `CONFIG_CMA=y` (fedora/generic/x86), which provides CONTIG_ALLOC, and `COMPACTION=y`.
- The docs say boot-time allocation is "the most reliable method of allocating huge pages as memory has
  not yet become fragmented".
- `hugetlb_cma=<size|%>` reserves "a CMA area of given size and allocate gigantic hugepages using the CMA
  allocator". When it is set, boot-time gigantic allocation is skipped. `hugetlb_cma_only` also exists.
- Sources: hugetlb.c (above), https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/fedora/generic/x86/CONFIG_CMA ,
  kernel-parameters, hugetlbpage (above)
- Design: the guaranteed mode can be boot parameters (`hugepagesz=1G hugepages=N`, or
  `default_hugepagesz=1G`) or `hugetlb_cma=24G`, which lets the host use the area for movable pages
  while the VM is off. Treat runtime 1G allocation without CMA as best-effort.

**F5.6 Overcommit (surplus pages).** (high)
- `nr_overcommit_hugepages`: "The maximum is nr_hugepages + nr_overcommit_hugepages". Surplus pages are
  taken from the normal pool on demand and returned when unused.
- Sources: vm.html, hugetlbpage (above)
- Design: an alternative to an explicit pool, but allocation then happens inside QEMU's start. The
  explicit pool in the prepare hook gives a clearer error.

**F5.7 hugetlbfs mounts and libvirt.** (high)
- systemd `dev-hugepages.mount`: `What=hugetlbfs`, `Where=/dev/hugepages`, `Options=nosuid,nodev`,
  `ConditionPathExists=/sys/kernel/mm/hugepages`.
- Mount option `pagesize=`: "If pagesize is not specified the platform's default huge page size ... will
  be used".
- qemu.conf: with `hugetlbfs_mount` unset, libvirt looks up a hugetlbfs mount in /proc/mounts. "The size
  of huge page served by specific mount point is determined by libvirt at the daemon startup". Guests
  create backing files under `$MOUNTPOINT/libvirt/qemu`. `memory_backing_dir` defaults to
  /var/lib/libvirt/qemu/ram (file backing only).
- Sources: https://raw.githubusercontent.com/systemd/systemd/main/units/dev-hugepages.mount ,
  hugetlbpage (above), https://gitlab.com/libvirt/libvirt/-/raw/master/src/qemu/qemu.conf.in
- Design: 2M pages work out of the box. 1G pages need an extra mount with `pagesize=1G` (or
  `default_hugepagesz=1G`) and a virtqemud restart after the mount appears.

**F5.8 Effect on the host when too many pages are reserved.** (medium-high)
- "Pages that are used as huge pages are reserved inside the kernel and cannot be used for other
  purposes"; "Huge pages cannot be swapped out under memory pressure".
- Fedora enables systemd-oomd: `user@.service` is killed when memory pressure exceeds 50% for 20 s, and
  swap use above 90% triggers kills on -.slice (Changes/EnableSystemdOomd, F34).
- The kernel defines no "safe limit".
- Sources: hugetlbpage (above), https://fedoraproject.org/wiki/Changes/EnableSystemdOomd
- Design: bluevm-host and the hook should refuse a pool that leaves less than a configured host reserve
  (ARSITEKTUR plans about 6–7 GB on 32 GB) after accounting MemAvailable, iGPU UMA and existing pools.
  Otherwise desktop apps can be killed by oomd rather than the VM failing cleanly.

## 6. polkit and pkexec

**F6.1 Action files and rules.** (high)
- Action files are installed "into the /usr/share/polkit-1/actions directory".
- `<defaults>` has `allow_any`, `allow_inactive` and `allow_active`, with values `no`, `yes`, `auth_self`,
  `auth_admin`, `auth_self_keep`, `auth_admin_keep`. The `_keep` variants keep the authorization "for a
  brief period (e.g. five minutes)"; the backend default is `5 * 60` seconds.
- JS rules are read from /etc/polkit-1/rules.d, /run/polkit-1/rules.d, /usr/local/share/polkit-1/rules.d
  and /usr/share/polkit-1/rules.d, processed in lexical order of basename.
- Sources: https://raw.githubusercontent.com/polkit-org/polkit/main/docs/man/polkit.xml ,
  https://raw.githubusercontent.com/polkit-org/polkit/main/src/polkitbackend/polkitbackendinteractiveauthority.c

**F6.2 How pkexec picks the action.** (high)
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
- Sources: https://raw.githubusercontent.com/polkit-org/polkit/main/docs/man/pkexec.xml ,
  https://raw.githubusercontent.com/polkit-org/polkit/main/actions/org.freedesktop.policykit.policy.in
- Design: ship data/bluevm/<id>.policy with exec.path = the installed helper's absolute path and
  auth_admin. Add no allow_gui (the helper is not an X11 app).

**F6.3 pkexec's sanitized environment.** (high)
- Only these variables are kept: SHELL, LANG, LINGUAS, LANGUAGE, LC_COLLATE, LC_CTYPE, LC_MESSAGES,
  LC_MONETARY, LC_NUMERIC, LC_TIME, LC_ALL, TERM, COLORTERM. DISPLAY and XAUTHORITY are kept only with
  the allow_gui annotation, which is "discouraged ... should only be used for legacy programs".
- For root, PATH is set to `/usr/sbin:/usr/bin:/sbin:/bin:<home>/bin`. HOME, USER, LOGNAME and
  PKEXEC_UID (the caller's uid) are set.
- Values are validated: SHELL must be in /etc/shells, and values other than XAUTHORITY must not contain
  "/", "%" or "..".
- The working directory becomes the target user's home unless `--keep-cwd` is given.
- Each run is logged ("Executing command").
- Sources: pkexec.xml (above), https://raw.githubusercontent.com/polkit-org/polkit/main/src/programs/pkexec.c
- Design: PYTHONPATH and LD_* are dropped. The repo wrapper still works because it inserts
  `os.path.dirname(__file__)` into sys.path. Arguments must be absolute paths (cwd becomes /root).
  Translations still work because LANG/LC_* are kept.

**F6.4 Program path, subject, details and exit codes.** (high)
- A relative program is resolved with `g_find_program_in_path`.
- The subject checked is the parent process: `pid_of_caller = getppid ()` plus start time.
- Details `program` (full path) and `command_line` are set. command_line is documented as "do not use
  this for any security checks, it is not secure".
- pkexec "does no validation of the ARGUMENTS passed"; programs should "never implicitly trust user
  input".
- Exit codes: 127 = not authorized or error, 126 = dialog dismissed, otherwise the program's status.
- Sources: pkexec.xml, pkexec.c (above)
- Design: the GUI runs `/usr/bin/pkexec <absolute helper> <subcommand> ...` as an argv list (no shell).
  The helper re-validates every argument (subcommand allow-list, PCI BDF/ID regexes, bounded integers).
  The helper must not use exit codes 126 or 127 itself.

**F6.5 Running from a source checkout.** (medium, inferred from F6.2)
- The exec.path of the packaged action will not match /home/.../bluevm-host, so pkexec falls back to
  org.freedesktop.policykit.exec (auth_admin, generic message showing the full path).
- Running user-writable code as root trusts the checkout.
- Design: acceptable for development, with that warning. Never install a policy whose exec.path points
  into a user-writable tree.

**F6.6 Temporary authorizations (`auth_admin_keep`).** (medium)
- They are stored per subject + action. Matching uses process identity (pidfd/pid, or the same UID,
  PPID, cgroup and controlling tty).
- So repeated pkexec calls from the same GUI process within about 5 minutes may not prompt again.
- Source: polkitbackendinteractiveauthority.c (above)
- Design: use `auth_admin` for host-modifying actions. `auth_admin_keep` is acceptable for read-only root
  `check` only if wanted.

**F6.7 The libvirt group.** (high)
- libvirt-daemon-common `%pre` runs `getent group libvirt >/dev/null || groupadd -r libvirt`
  ("'libvirt' group is just to allow password-less polkit access to libvirt").
- libvirtd.rules allows members to manage system libvirt without a password.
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

**F7.4 SELinux labels after rename.** (high)
- Moved or renamed files keep their existing label (RHEL "Maintaining SELinux Labels"). The Fedora wiki
  example: a file created in /tmp and moved to /etc "will continue to have tmp_t"; the fix is restorecon.
- Python libselinux: `selinux.restorecon(path, recursive=False, verbose=False, force=False, nthreads=1)`
  calls `selinux_restorecon_parallel()` with `SELINUX_RESTORECON_IGNORE_DIGEST|SELINUX_RESTORECON_REALPATH`.
  `selinux.install(src, dest)` is `shutil.move` plus restorecon.
- Relevant contexts: /etc/default/grub → `bootloader_etc_t`; `/etc/modprobe\.d(/.*)?` →
  `modules_conf_t`; `/etc/libvirt/hooks(/.*)?` → `virt_hook_t`.
- Sources: https://docs.redhat.com/en/documentation/red_hat_enterprise_linux/7/html/selinux_users_and_administrators_guide/sect-Security-Enhanced_Linux-Working_with_SELinux-Maintaining_SELinux_Labels_ ,
  https://www.fedoraproject.org/wiki/SELinux/mvcpinstall ,
  https://raw.githubusercontent.com/SELinuxProject/selinux/main/libselinux/src/selinuxswig_python.i ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/admin/bootloader.fc ,
  https://raw.githubusercontent.com/fedora-selinux/selinux-policy/rawhide/policy/modules/system/modutils.fc , virt.fc (F4.10)
- Design: create the temp file in the target directory, so it inherits that directory's label, which is
  correct for modprobe.d, dracut.conf.d and hooks. Run restorecon on the final path after the rename.
  For a file whose label differs from its directory (/etc/default/grub), set the create context from the
  policy before creating the temp file, or leave that file to grubby. Fall back to `/usr/bin/restorecon`
  if python3-libselinux is missing.

**F7.5 Backups with shutil keep xattrs but not ownership.** (high, docs; medium for security.selinux specifically)
- `copystat()` "also copies the 'extended attributes' where possible" on Linux, but "file owner and group
  are lost as well as ACLs".
- Source: https://docs.python.org/3/library/shutil.html
- Design: keep a backup manifest of path, sha256, mode, uid, gid, SELinux context and whether the file
  existed. Restore with an atomic write, fchown/fchmod and restorecon.

## 8. Fedora 45 Workstation readiness besides IOMMU and hugepages

**F8.1 Package dependency chain.** (dependencies high; default install content low)
- libvirt-daemon-kvm requires qemu-kvm and the QEMU/network/nodedev/storage drivers.
- libvirt-daemon-driver-qemu 12.6.0-2.fc45 requires swtpm-tools, systemd-container, numad and
  qemu-common.
- qemu-system-x86-core 11.1.2-1.fc45 requires edk2-ovmf, seabios-bin and seavgabios-bin.
- gnome-boxes requires libvirt-daemon-kvm and libvirt-daemon-config-network. Whether F45 Workstation
  installs Boxes by default is unconfirmed (pagure fedora-workstation #179 discussed removing it).
- Sources: https://gitlab.com/libvirt/libvirt/-/raw/master/libvirt.spec.in ,
  https://packages.fedoraproject.org/pkgs/libvirt/libvirt-daemon-driver-qemu/fedora-45.html ,
  https://packages.fedoraproject.org/pkgs/qemu/qemu-system-x86-core/fedora-45.html ,
  https://packages.fedoraproject.org/pkgs/gnome-boxes/gnome-boxes/fedora-45.html , https://pagure.io/fedora-workstation/issue/179
- Design: `check` tests the installed packages. Installing them is a host change: offer it with
  confirmation, for example `dnf install @virtualization`, or a minimal set of libvirt-daemon-kvm,
  libvirt-daemon-config-network, edk2-ovmf and swtpm-tools.

**F8.2 Services: modular daemons; presets enable but do not start.** (medium-high)
- Modular daemons have been the Fedora default since F35 ("a default install of libvirt in Fedora is
  only expected to provide the QEMU libvirt daemon").
- fedora-release f45 "presets: Improve virt presets" enables virtqemud.socket, virtqemud-ro.socket,
  virtqemud-admin.socket, virtlogd.socket and virtlockd.socket, next to virtqemud.service.
- libvirt.spec `%posttrans` runs `systemctl --no-reload preset` on newly installed units but does not
  start them.
- Sources: https://fedoraproject.org/wiki/Changes/LibvirtModularDaemons ,
  https://public-inbox-communishift-public-inbox-poc.apps.fedora.cj14.p1.openshiftapps.com/git-commits/178635457798.1.2331227510661417654.rpms-fedora-release-4542c709b60e@fedoraproject.org/T/ ,
  libvirt.spec.in (above)
- Design: `check` reports `systemctl is-enabled/is-active virtqemud.socket`. Setup may offer
  `systemctl enable --now virtqemud.socket`; rollback is `disable --now` if blueVM enabled it.

**F8.3 Secure Boot and lockdown need no workaround.** (medium-high)
- Fedora x86 kernels have `CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT=y`, so Secure Boot enables lockdown
  (integrity).
- Only out-of-tree unsigned modules are blocked (kvmfr later needs MOK). kvm_amd, vfio and vfio-pci are
  in-tree.
- Sources: https://gitlab.com/cki-project/kernel-ark/-/raw/os-build/redhat/configs/common/generic/x86/CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT ,
  kernel-parameters `lockdown=`
- Design: never suggest disabling Secure Boot or lockdown for Phase 4.

**F8.4 Fedora 45 replaces fbcon with kmscon as the default VT console.** (change high; GPU impact unknown)
- Accepted F45 change: "Install kmscon by default". autovt@.service points to kmsconvt@.service. fbcon
  stays compiled in, and the change can be reverted by not installing kmscon.
- The change page does not say whether kmscon opens every DRM device.
- Source: https://fedoraproject.org/wiki/Changes/UseKmsconVTConsole
- Design: include kmscon in the runtime-detach hardware test (F3.3). It could hold the nouveau DRM node.

**F8.5 Other F45 points that affect Phase 4.**
- dmesg is restricted (F1.7).
- Intel IOMMU is not on by default (F1.5).
- virtqemud_t is permissive (F4.10).
- /usr/sbin is merged into /usr/bin (F2.8).
- systemd-oomd is on (F5.8).
- Plymouth uses simpledrm (F3.6).
- nouveau runs GSP on Ampere (F3.4).
- There is no Fedora-specific obstacle requiring SELinux to be permissive or Secure Boot to be off.

---------------------------------------------------------------------------------------------------

## Open questions (need the reference hardware or an owner decision)

1. Is nouveau in the F45 initramfs on the reference install (`lsinitrd | grep -E 'nouveau|vfio'`), and
   does plymouthd.defaults set UseSimpledrm? This decides whether softdep alone can work.
2. Does GNOME Shell (and F45's kmscon) open the nouveau DRM node of the RTX 3070 Ti, and does
   managed='yes' detach/reattach survive 20 cycles? This decides between `mutter-device-ignore`/udev
   tags and early vfio-pci binding.
3. Is the libvirt system stack (libvirt-daemon-kvm, config-network, edk2-ovmf, swtpm-tools) present
   on a clean F45 Workstation, and are the virtqemud sockets enabled or active after install?
4. On the installed policy, confirm that `matchpathcon /etc/libvirt/hooks/qemu.d/bluevm` gives virt_hook_t
   and that `semanage permissive -l` lists virtqemud_t. Check for AVCs from the hook while it writes
   /proc/sys/vm/nr_hugepages and /sys/kernel/mm/hugepages.
5. Does /etc/kernel/cmdline exist on a clean F45 install, and is /boot/loader/entries 0700? This affects
   rollback seeding and what the unprivileged GUI can read.
6. Support or refuse systemd-boot (sdubby), UKI and ostree installs? Owner decision; refusing is the
   safe default.
7. How fast and how reliable is runtime allocation of 12288 x 2 MiB pages after long uptime on 32 GB, and
   is compact plus one retry enough? Should "mode terjamin" use hugetlb_cma or boot-time 1G pages?
8. Does the ASRock B550 Pro4 "IOMMU: Auto" setting expose IVRS, or must it be "Enabled"?
9. Is the auth_admin_keep reuse across pkexec calls from one GUI process wanted, or should every
   host-modifying call prompt (auth_admin)?
