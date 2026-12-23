> **Catatan untuk pembaca (21 Desember 2026).** Ini rancangan teknis final wizard pembuatan VM dan provisioning Fase 3 blueVM. Isinya ditulis dalam bahasa Inggris karena menjadi spesifikasi langsung untuk kode dan tes.
>
> - **Status:** rancangan, belum diimplementasikan. Status implementasi tiap bagian (W0–W6) dicatat di [PROGRESS](../PROGRESS.md#fase-3-wizard-vm-passthrough), bukan di sini.
> - **Review:** rancangan v1 sudah direview untuk keselamatan/UX dan kemampuan uji (45 temuan). Tanggapan tiap temuan ada di bagian 13.
> - **Rujukan:** rancangan [Fase 4](FASE4-BLUEVM-HOST.md) dan [fakta platform](FASE4-FAKTA-PLATFORM.md) ada di folder ini. Rujukan ke `map-*.md`, `review-*.md`, `spec-v1.md`, dan berkas probe adalah berkas kerja yang tidak disimpan di repo.
> - **Hardware:** belum ada isi rancangan ini yang dicoba di hardware nyata. Hal yang harus dicek di hardware ada di bagian 9.

# blueVM Phase 3: setup wizard and resumable provisioning (design spec, final)

Status: the slices W0 to W5 are **implemented** and **pass synthetic tests**;
nothing of them is **verified on real hardware**. W6, the guide for the user, is
still open. PROGRESS keeps these three words apart for each item.
A valid XML, a successful define on the test driver or a screenshot of the
wizard never makes a Windows step "verified".

This is the final revision of `spec-v1.md`. It answers `review-safety.md`
(SAF-01 to SAF-24) and `review-tests.md` (T-01 to T-21). Section 13 lists
each finding and what changed.

Fact labels:

- **[V]** verified on the libvirt 12.0.0 test driver in WSL by a probe in this
  folder:
  - the v1 probes `probe1.py`, `probe2.py`, `probe_meta*.py`, `probe_pages.py`
    and `probe_installer.py`;
  - the reviewers' probes `safety_probe*.py`, `tests-probe*.py` and
    `tests-lintprobe.sh`;
  - the final probes `final_probe.py` and `final_probe2.py`.

  Each probe's output is in the `.out` file next to it.
- **[S]** read in the libvirt or virt-manager source, not executed.
- **[D]** documented upstream.
- **[U]** unverified. It needs the reference host (Fedora 45, Ryzen 5 5500GT,
  RTX 3070 Ti, 32 GB) or a real Windows 11 guest.

Inputs:

- `spec-v1.md`, `review-safety.md`, `review-tests.md`, `map-bluevm.md` and
  `map-upstream.md` (this folder), and the probe outputs.
- `../phase4/spec-v1.md`, `../phase4/facts.md` (kept in the repo as [FASE4-FAKTA-PLATFORM.md](FASE4-FAKTA-PLATFORM.md)) and
  `../phase4/review-security.md`. `../phase4/spec.md` did not exist when this
  revision was written. This design depends only on Host Check result ids and
  attributes, never on Phase 4 modules.
- The repo at upstream base 12909e1ef plus the blueVM files, read-only.

**New [V] facts from the final probes** (`final_probe.out`,
`final_probe2.out`):

- **Volume types.** On upstream `testdriver.xml`:
  - the block volume `/dev/sda1` has `vol.info()[0] == VIR_STORAGE_VOL_BLOCK`
    (1);
  - a logical-pool volume also has 1;
  - a file volume has `VIR_STORAGE_VOL_FILE` (0).

  `build_guest(..., disk_path="/dev/sda1")` gives a virtio disk with
  `type == "block"`.
- **Undefine.** After `undefine()`, `lookupByUUIDString` fails with code 42
  (`VIR_ERR_NO_DOMAIN`).
- **Suspend.** `suspend()` gives state 3 (`VIR_DOMAIN_PAUSED`), and `isActive()`
  stays 1.
- **XML reads.** Two consecutive `XMLDesc(INACTIVE|SECURE)` reads return equal
  text. A provisioning `setMetadata` changes it.
- **Hostdev `managed`.** It parses as True on a profile build. A
  `managed='no'` hostdev is stored as written, and the test driver starts that
  VM, so it cannot model libvirt's refusal.
- **Reset NVRAM.** `createWithFlags(VIR_DOMAIN_START_RESET_NVRAM)` (value 32)
  fails with code 8 on the test driver.
- **NUMA nodes.** `conn.getInfo()[4]` is 1 on `testdriver.xml` and on
  `bluevm-amd.xml`.
- **Static domains.**
  - Static test-driver domains are running unless the driver file says
    otherwise.
  - `<test:runstate>5</test:runstate>` makes one shut off, and `<test:transient/>`
    makes one transient.
  - All of them are persistent unless marked transient.
- **Backing files.** `DeviceDisk.get_volmap(conn)` maps the backing paths of
  fixture volumes to the volumes that use them.

---

## 0. Scope

### In scope (v1)

1. **The wizard.** A GTK wizard in `virtManager/bluevm/` runs these pages:
   1. Host: the Host Check summary.
   2. Resources: the memory preset (default 24 GiB, balanced 16 GiB or
      custom), the CPU strategy and the VM name.
   3. Media: the Windows 11 ISO, the virtio-win ISO and the disk. The disk is
      either a new qcow2 volume in an active dir, fs or netfs pool, or an
      existing image file or file volume (section 3.5).
   4. GPU and display: the NVIDIA GPU with all its functions, and the display
      (Looking Glass, or a monitor on the GPU).
   5. Summary: the resources, every warning, the device changes between
      installation and final state, and what must happen before the first
      start.
   6. Create.
2. **Provisioning.** A resumable state machine runs after Create, with these
   stages:
   1. the Windows installation;
   2. the official NVIDIA and virtio drivers;
   3. the Looking Glass host, or the direct monitor;
   4. security reports for Secure Boot, TPM 2.0, VBS and HVCI (what the user
      reports; blueVM never infers or fakes them);
   5. device finalisation;
   6. a functional test checklist.
3. **Checklists.** Steps inside Windows are checklists the user confirms.
   Nothing reads the screen or automates Windows.
4. **Saved progress.** Progress is saved in the domain definition, so it
   survives host and guest reboots and virt-manager restarts.
5. **Libvirt operations.** The wizard performs these, each only after the user
   confirms it, as upstream createvm does:
   - creating a qcow2 volume in an existing active pool;
   - defining the VM;
   - starting it and forcing it off;
   - redefining it to finalise it or to restore the setup display;
   - deleting a VM that blueVM made, only before Windows is installed
     ("Start Over", section 4.6).
6. **One coordinated `profile.py` change**, only if the owner approves O-W17:
   the GPU hostdevs get `managed='no'` (slice W0, section 7).

The design never does any of these:
- changes the host configuration (that is Phase 4);
- changes a VM without a valid blueVM marker;
- starts a VM from Create;
- gives the VM a host block device, partition or whole disk.

### Out of scope (declined, not designed)

The T0 to T5 track is not designed: the artifact audit, "hardware coherence"
normalisation for anti-cheat acceptance, and Valorant/Vanguard acceptance
tests. In particular:

- `virtinst/bluevm/artifacts.py` is not imported, used, extended or tested.
  The generic registration test (section 6.7) globs every blueVM file. For
  artifacts.py, as for every other module, it only checks that the file is
  listed in `meson.build`, and parses its source text to see whether it
  calls `_()`. It never imports or runs the module. If the owner removes the
  file, the glob follows without any test change.
- There is no `compatibility.py` artifact audit.
- Nothing changes or adds any of the following: KVM hidden state, the Hyper-V
  vendor_id, SMBIOS or sysinfo, the CPUID hypervisor bit, timers, ACPI tables,
  chosen MAC OUIs, device renaming, or anything else that hides or disguises
  virtualization from guest software.
- Finalisation only removes install-only devices, and in Looking Glass mode
  switches the emulated video to `none`. Both are for function reasons.

### Not in v1 (later slices, section 12)

- Diagnostics export (W7).
- USB or input passthrough. Direct-monitor mode keeps the emulated display
  and the console window as its keyboard and mouse path (W-D17).
- A host block device, partition or dedicated disk as the VM disk. That waits
  for Phase 4's shared host-storage guard and an owner decision (O-W18).
- A qemu-guest-agent channel.
- Pre-Create drafts.
- A Phase 4 "Fix..." button inside the wizard.

---

## 1. Decisions at a glance

| ID | Decision | Why (facts) |
|---|---|---|
| W-D1 | **Two new GTK-free modules.** `virtinst/bluevm/wizard.py` holds the choices, host facts, page checks, preview and create. `virtinst/bluevm/provisioning.py` holds the record, stages, readiness, start gate, finalisation and lifecycle actions. What both need about disk images, the search for their users and the comparison of paths, is in `virtinst/bluevm/diskusers.py` (W1b). W1 to W6 do not edit `profile.py`, `plan.py`, `detect.py`, `hostcheck.py` or `hostfs.py`. The only `profile.py` change is W0 (O-W17), owned by the profile owner. | profile.py and hostfs.py are under concurrent edits, and Phase 4 S1/S2 own hostcheck.py and hostfs.py. The public APIs suffice (section 3.1). |
| W-D2 | **Create never starts the VM.** Create may create the volume, then builds, defines and writes the record. The first start is a provisioning action behind a fresh start gate. | Upstream starts a transient VM before it defines one, so a failed start leaves nothing ([D] createvm/installer). The first blueVM start often fails before Phase 4 has prepared the host. Defining first keeps the VM and its progress so the user can retry. |
| W-D3 | **Progress lives in domain metadata.** It is one element in its own namespace, `urn:bluevm:libvirt:provisioning:1.0`, with prefix `bluevmprov`. It is never stored in the marker namespace, in gsettings or in a file. | [V] A write in the marker namespace replaces `<bluevm:vm>`. [V] A second namespace sits beside the marker and is removed on its own. Section 6.4 tests that it survives parse and redefine under both XML backends (T-19). Metadata travels with the VM and fires METADATA_CHANGE events. |
| W-D4 | **The marker is checked before every write.** `require_bluevm_domain()` runs on fresh inactive XML before each define, setMetadata, start, destroy, undefine and volume delete. It requires a persistent domain, a valid `<bluevm:vm>` marker of a supported version, and the UUID the record expects. A parametrised refusal matrix tests every action (section 6.4). | This is a project rule: never change a VM that is not a blueVM VM. |
| W-D5 | **Finalisation and restore are one `defineXML` of the parsed SECURE inactive XML while the VM is shut off.** The raw libvirt text of that read is kept for the rollback. The XML is read again and compared right before the define. `set_defaults` is never called. A post-check runs after the define and rolls back on any mismatch. | [V] probe2: `set_defaults` on a parsed guest adds a pty console and two spicevmc redirdevs. [V] tests-probe-secure: a non-SECURE redefine loses a graphics password. The test driver lacks detachDeviceFlags. |
| W-D6 | **One planner.** `plan_finalization()` produces both the summary's plain-language install-to-final difference and the change that finalisation applies. | The preview and the applied change cannot diverge. |
| W-D7 | **A new disk volume is created inside the Create job, after confirmation.** The preview builds the guest without a disk and adds a "planned disk" line. Create rebuilds with the real volume and stops if new warnings appear. | `build_guest()` requires an existing disk ([V] probe1). |
| W-D8 | **The virtio-win ISO is required** in the wizard. | The virtio disk and NIC have no in-box Windows driver. |
| W-D9 | **In-guest steps are checklists the user confirms.** Security values are user-reported, with a timestamp and the Windows build the user typed. They are never inferred, including from the install XML. | There is no qemu-ga channel, and the test driver has no getGuestInfo ([V] code 3). |
| W-D10 | **Host readiness is never stored.** It is measured before Create (W-D19), when the Start button is pressed, and again right before `dom.create()` (SAF-10). The hand-off to Phase 4 is through Host Check result ids and their advice/action text. Phase 3 never calls pkexec, `bluevm-host` or hostclient. | No dependency on Phase 4 internals. |
| W-D11 | **UI:** a separate wizard window (`vmmBlueVMWizard`, a tabless notebook like createvm), a "Setup" tab in the blueVM window for resuming, and two new items in the blueVM menu. No hook in `createvm.py`. | Upstream stays unchanged. Resuming is possible after any restart. |
| W-D12 | **The privileged-QEMU connection check (`qemu:///system`) belongs to the wizard.** It is not a new Host Check id. | Phase 4 S1 owns hostcheck.py. |
| W-D13 | **Deleting is narrow.** A Create rollback deletes only the volume this run created, and only when no VM was defined or the defined VM is gone. Start Over deletes a volume only when the user opts in, the record names it, its key and path match, the discarded VM used it, `disk_users()` finds no other VM and no image built on it, and the VM is gone. Every doubt keeps the volume. User-chosen storage is never deleted. | [V] safety_probe: undefining a running VM makes it transient, and `vol.delete` still succeeds (SAF-06). |
| W-D14 | **Finalisation removes the install DVD drives** instead of only ejecting them. | The final device set equals the profile's final build. |
| W-D15 | **No install variant without huge pages, and no 1 GiB pages in the wizard.** The start gate measures the host's default huge page size. | The XML writes `<hugepages/>` with no page size ([V] profile.py). |
| W-D16 | **Storage safety.** In v1, the disk and both ISOs must be a regular file or a volume with `info()[0] == VIR_STORAGE_VOL_FILE`. This is checked four times: on the media page, after the build (the authoritative check), right before the define, and at every start (`start-disk`). | SAF-01. On the reference host one NVMe holds native Windows, Fedora and the shared ESP. [V] A block volume gives `<disk type='block'>`. |
| W-D17 | **Direct-monitor mode keeps the emulated VGA after finalisation.** Only the DVD drives are removed. The console window stays the keyboard and mouse path until USB passthrough exists. | SAF-04 option (b). virt-manager's input-grabbing display exists only with a SPICE display channel ([S] viewers.py:629-640). |
| W-D18 | **GPU hostdevs use `managed='no'`** (O-W17, slice W0). Then libvirt refuses to start the VM while a host driver holds the card, whichever start path is used ([S] virhostdev.c). Until W0 lands, or Host Check shows Phase 4's hook as OK, the summary, the Create confirmation, the Setup tab banner and the guide warn the user to start the VM only with blueVM's Start button. | SAF-03. [V] The profile writes `managed='yes'` today. |
| W-D19 | **"Before the first start" is computed before Create** by the same pure readiness function as the start gate, and the summary shows it. | SAF-09. |
| W-D20 | **Safety decisions are enforced in pure code:** <br>- the remote acknowledgement (`start_vm(..., acknowledged=)`); <br>- the perms-fix-ignore filter (`fix_access(..., ignored_dirs=)`); <br>- the disk acknowledgements (`WizardChoices` fields checked by `check_page`, `build_preview` and `create_vm`). | T-10. Upstream CI does not run the GTK tests. |
| W-D21 | **GTK import and call rules.** GTK modules import `vmwindow`, `createvm`, `manager` and `details` only inside handlers. They call pure functions through the module attribute (`provisioning.start_vm(...)`). | T-01: [V] importing vmwindow or createvm without a display aborts the process (SIGABRT). T-16: monkeypatching then works. |
| W-D22 | **The record XML is built with `xml.etree.ElementTree`**, not XMLBuilder. | T-19: test_checkprops would require every XMLProperty to be exercised in CI. |

---

## 2. Files

| Path | Kind | Slice | Purpose |
|---|---|---|---|
| `virtinst/bluevm/profile.py` | modified-bluevm | W0 (only with O-W17) | `_add_hostdevs` sets `managed = False`. The docstring says why. Nothing else changes. |
| `tests/test_bluevm_profile.py` | test | W0 | Assert `managed='no'` on every hostdev and regenerate the compare files. |
| `tests/data/bluevm/compare/profile-default.xml`, `profile-install.xml` | data | W0 | Regenerated with `managed='no'` |
| `virtinst/bluevm/provisioning.py` | new | W1 | Record model and XML, metadata store, marker check, stages, `evaluate()`, readiness and start gate, start/force-off/finalise/restore/discard/adopt, confirmations |
| `virtinst/bluevm/wizard.py` | new | W2 | `WizardChoices`, `HostFacts`/`gather_host_facts()`, `refresh_pools()`, CPU options, page checks, storage safety, path access, `build_preview()`, `create_vm()` with rollback |
| `virtinst/bluevm/diskusers.py` | new | W1b | Who uses a disk image (`disk_users()`, `DiskUsers`) and the comparison of storage paths, shared by `wizard.py` and `provisioning.py`. It imports no other blueVM module. |
| `virtManager/bluevm/wizard.py` | new | W4 | `vmmBlueVMWizard` window (GTK) |
| `ui/bluevm-wizard.ui` | new | W4 | Wizard window, GTK 3.22 |
| `virtManager/bluevm/setup.py` | new | W5 | `vmmBlueVMSetup` page (Setup tab, GTK) |
| `ui/bluevm-setup.ui` | new | W5 | Setup page, GTK 3.22 |
| `virtManager/bluevm/window.py` | modified-bluevm | W5 | Setup tab; `show_instance(parentobj, conn, page=None, vm_uuid=None)` |
| `ui/bluevm-window.ui` | modified-bluevm | W5 | Second notebook page `setup-align`, tab "_Setup" |
| `virtManager/bluevm/menu.py` | modified-bluevm | W5 | Items "_New Windows VM..." and "Continue _Setup..." |
| `virtinst/bluevm/meson.build` | modified-bluevm | W1, W1b, W2 | Insert `provisioning.py`, `diskusers.py` and `wizard.py` in sorted position inside the existing `files()` list |
| `virtManager/bluevm/meson.build` | modified-bluevm | W4, W5 | Insert `wizard.py` and `setup.py` in sorted position |
| `ui/meson.build` | upstream-hook | W4, W5 | Insert the `.ui` files in sorted position inside the existing `# blueVM:` list `bluevm_ui_files` |
| `po/POTFILES` | upstream-hook | W1, W2, W4, W5 | Insert the new translatable files in sorted position inside the existing `# blueVM:` block |
| `tests/conftest.py` | upstream-hook | W3 | Widen the blueVM GTK guard from one file name to `test_bluevm_ui.py` plus `test_bluevm_*_ui.py` |
| `tests/bluevm_gtkstub.py` | test | W3 | Shared GTK and virt-manager stand-ins, moved from `tests/test_bluevm_ui.py` and extended (section 6.6) |
| `tests/test_bluevm_ui.py` | test | W3, then W5 (hand-over) | W3: import the stand-ins from the stub module (underscore aliases kept), and add the no-display import test. W5: update the pinned menu and window tests. |
| `tests/test_bluevm_gtkguard.py` | test | W3 | Pure: the conftest name rule, and the AST import guard of `virtManager/bluevm/*.py` (runs without GTK) |
| `tests/bluevm_testutil.py` | test | W1 | Shared pure test helpers: URIs, the fake host tree, the `xml_backend` fixture, connection and domain wrappers, state snapshots, the forbidden-element list |
| `tests/test_bluevm_provisioning.py` | test | W1 | Pure tests of provisioning.py on test:/// URIs |
| `tests/test_bluevm_wizard.py` | test | W2 | Pure tests of wizard.py on test:/// URIs |
| `tests/test_bluevm_diskusers.py` | test | W1b | Pure tests of the path comparisons of diskusers.py, and the guard that no other blueVM module searches for disk users on its own |
| `tests/test_bluevm_registration.py` | test | W1, or Phase 4 S9 if S9 lands first | Pure, glob-based registration test (section 6.7) |
| `tests/test_bluevm_wizard_ui.py` | test | W4 | GTK wizard tests without a display |
| `tests/test_bluevm_setup_ui.py` | test | W5 | GTK Setup tab tests without a display |
| `tests/data/testdriver/bluevm-wizard.xml` | data | W1 | Test-driver host modelled on the reference host, with every pool, volume, network and static domain that W1 and W2 need (section 6.2) |
| `tests/data/bluevm/compare/wizard-install.xml` | data | W1 | virtinst XML of the install build on the reference topology |
| `tests/data/bluevm/compare/wizard-final.xml` | data | W1 | Looking Glass mode after `apply_plan(plan_finalization(...))` |
| `tests/data/bluevm/compare/wizard-final-direct.xml` | data | W1 | Direct mode after finalisation (VGA kept, DVDs removed) |
| `docs/PANDUAN-WIZARD.md` | doc | W6 | User guide (Indonesian): wizard, Setup checklist, recovery, what is user-reported, the "Prepare the GPU" hand-off section |
| `docs/ARSITEKTUR.md` | doc | W6 | New modules, metadata namespace, create/start/finalise flows, rollback rules, the managed='no' start flow (if O-W17) |
| `docs/PROGRESS.md` | doc | every slice (own lines), W6 | Status facts per slice using the three status words |

**Shared registration files.** `virtinst/bluevm/meson.build`,
`virtManager/bluevm/meson.build`, `ui/meson.build` and `po/POTFILES` hold
sorted lists, and Phase 4 inserts into the same lists. Each slice inserts its
own lines in sorted position inside the existing blueVM block. It never
reorders or edits lines that another slice wrote. The coordinator merges with
Phase 4 (T-17).

**Hand-over of `tests/test_bluevm_ui.py`.** The file passes through these
owners in a fixed order:
1. the round-2 UI agent, which owns it now (it grew from 1328 to 2129 lines
   during the review);
2. W3;
3. W5.

Phase 4 S10 also touches it. S10 and W5 run one after the other, in the order
the coordinator picks. W3 keeps the underscore names (`_FakeGObjectUI` and
the others) as aliases, so S10's text still holds (section 7).

---

## 3. Pure model: `virtinst/bluevm/wizard.py`

The module is GTK-free. It imports only virtinst, libvirt and the blueVM pure
modules, including `provisioning`. Every function takes a virtinst connection
(`VirtinstConnection`; GTK passes `vmmConnection.get_backend()`). When called
from GTK, each function runs in a worker thread.

### 3.1 Public APIs it consumes

- **`profile`**: `build_guest`, `ProfileOptions`, `parse_guest`,
  `DEFAULT_VM_NAME`, `LOOKING_GLASS_SHMEM_NAME`, `looking_glass_shmem_mib`,
  `WIN11_MIN_MEMORY_GIB`, `WIN11_MIN_VCPUS`.
- **`plan`**: `plan_memory`, `max_vm_gib`, `plan_cpus`, `PROFILE_DEFAULT`,
  `PROFILE_BALANCED`, `PROFILE_VM_GIB`, `STRATEGY_*`, `HUGEPAGE_2M_KIB`,
  `HOST_MIN_GIB`.
- **`qemuhook`** (Phase 4): `DomainInfo` and `overhead_kib()`, what the start
  hook counts for QEMU. `plan.py` takes the memory that the host keeps from it
  too (gui-2).
- **`topology`**: `HostTopology.from_conn`.
- **`detect`**: `find_gpus`, `sysfs_class_lookup`, `sysfs_driver_lookup`,
  `GPU_NVIDIA`, `IOMMU_READY`, `PCIAddress`.
- **`hostfs`**: `local_hostfs`.
- **`hostcheck`**: `run_host_checks`, `summarize`, `CheckResult`, `STATUS_*`,
  `CHECK_KVM`, `CHECK_SPICE`, `CHECK_FIRMWARE`, `CHECK_TPM`.
- **`provisioning`** (W1): `readiness_items`, `start_paths_unguarded`,
  `relevant_results`, `new_record`, `plan_finalization`,
  `describe_finalization`, `discard_vm`, `require_bluevm_domain`,
  `write_record`, `boot_vga_state`, `meminfo_value_kib`, `hostdev_address`,
  `GateItem`, and `AccessProblem` and `find_access_problems` (section 3.6).
- **`diskusers`** (W1b): `DiskUsers`, `disk_users`, `storage_path`,
  `volume_at`, `same_file`, `is_within`, `is_host_device`. Only that module
  calls `DeviceDisk.path_in_use_by` and `DeviceDisk.get_volmap`.
- **Upstream**:
  - `DeviceDisk.TYPE_FILE` and `DeviceDisk.build_vol_install`;
  - `diskbackend.set_dirs_searchable`;
  - `StoragePool` (to parse the pool XML);
  - `generatename.generate_name` and `generatename.check_libvirt_collision`;
  - `Guest.validate_name`;
  - the libvirt constants `VIR_STORAGE_VOL_*` and `VIR_ERR_NO_DOMAIN`.

The module never uses private names of other modules. The two small host
readers (MemTotal, and boot_vga through `HostFS.read_text`) are public helpers
of `provisioning.py`, so that the wizard and the start gate share them.

### 3.2 Constants

```python
PAGE_HOST = "host"
PAGE_RESOURCES = "resources"
PAGE_MEDIA = "media"
PAGE_GPU = "gpu"
PAGE_SUMMARY = "summary"
PAGES = (PAGE_HOST, PAGE_RESOURCES, PAGE_MEDIA, PAGE_GPU, PAGE_SUMMARY)

MEMORY_CUSTOM = "custom"          # in addition to plan.PROFILE_DEFAULT / PROFILE_BALANCED
DISK_NEW = "new"
DISK_EXISTING = "existing"
DEFAULT_DISK_GIB = 128            # O-W2: upper bound of the suggested size
HOST_DISK_RESERVE_GIB = 20        # O-W2: space a new disk may not take without the growth tick
MIN_DISK_GIB = 64                 # Windows 11 minimum storage; smaller sizes warn
QCOW2_POOL_TYPES = ("dir", "fs", "netfs")
LG_RESOLUTIONS = ((1920, 1080), (2560, 1440), (3840, 2160))
CREATE_BLOCKING_CHECKS = (CHECK_KVM, CHECK_SPICE, CHECK_FIRMWARE, CHECK_TPM)
VIRTIO_WIN_HINT = "/usr/share/virtio-win/virtio-win.iso"   # pre-filled only if it exists locally
VM_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")              # SAF-11, on top of Guest.validate_name
MAX_VOLUME_NAME_CHARS = 255       # of a file name, and of the setup record
MAX_VM_NAME_CHARS = 200           # leaves room for "-2.qcow2", "_VARS.qcow2" and the like
```

v1's `HOST_DISPLAY_DRIVERS` is gone. The checks now classify functions by
PCI class (SAF-02, section 4.7).

### 3.3 Host facts (read-only)

```python
class FunctionInfo:      # one PCI function of a GPU
    address: PCIAddress
    name: str            # libvirt product name
    pci_class: int | None
    is_display: bool     # PCI base class 0x03
    driver: str | None   # current host driver: "nouveau", "vfio-pci", "" (none), None (unknown)

class GPUChoice:
    address: PCIAddress            # primary function (GPUInfo.address)
    name: str
    functions: list[FunctionInfo]  # GPUInfo.passthrough_addresses order
    boot_vga: bool | None          # provisioning.boot_vga_state()
    ready: bool                    # not_ready_reason is None
    not_ready_reason: str | None   # translated
    vms: dict[str, bool]           # each VM that has the GPU already -> it runs with it now

    passthrough_addresses -> list[PCIAddress]

class PoolInfo:
    name: str; uuid: str; pool_type: str; target_path: str | None
    capacity: int; available: int  # bytes, from virStoragePool.info() as libvirt last measured them
    is_default: bool               # name == "default"
    can_create_qcow2: bool         # pool_type in QCOW2_POOL_TYPES

class HostFacts:
    uri: str
    is_remote: bool
    conn_problem: str | None        # section 3.7; blocks the wizard
    host_files_read: bool           # a HostFS was used
    host_memory_kib: int | None
    host_memory_source: str | None  # "meminfo" | "nodeinfo" | None
    topology: HostTopology | None
    topology_error: str | None
    gpus: list[GPUChoice]           # every NVIDIA display GPU, ready or not
    pools: list[PoolInfo]           # active pools only, default first, then by name
    networks: dict[str, bool]       # name -> active, every network libvirt lists
    virtio_win_hint: str | None

    ready_gpus -> list[GPUChoice]
    gpu(address) -> GPUChoice | None

def refresh_pools(conn) -> None
def gather_host_facts(conn, hostfs=None, topology=None) -> HostFacts
```

`gather_host_facts` only reads. It never refreshes, starts or creates
anything. Its rules:

- **Host files (T-10 order).** On a remote connection
  (`conn.is_remote()`), no host file is read and `local_hostfs` is never
  called, even when a `hostfs` is passed. Otherwise
  `hfs = local_hostfs(conn, hostfs)`. That is None on a test connection
  without an injected HostFS.
- **GPUs.**
  - Call `find_gpus(conn, sysfs_class_lookup(hfs), sysfs_driver_lookup(hfs))`
    when `hfs` exists, else `find_gpus(conn)`. Keep `kind == GPU_NVIDIA`.
  - `FunctionInfo.pci_class` and `driver` come from the function's
    `PCIDeviceInfo`. The driver is used only when `driver_known`.
  - `boot_vga = provisioning.boot_vga_state(hfs, address)`:
    - None without `hfs`, or when the device directory is missing;
    - False when the `boot_vga` file is missing, because the kernel creates
      that file only for VGA-class devices ([S] drivers/pci/pci-sysfs.c);
    - True for the text "1";
    - False otherwise.

    This settles v1's contradiction (T-20).
  - A GPU is not ready for the first of these reasons that applies:
    1. It has a USB controller, which some cards use for a USB-C port: a
       function of class 0x0c03xx in its slot, whose driver is known and is
       not vfio-pci (`GPUInfo.has_host_usb` in `detect.py`). The host takes
       that function at every boot, and Phase 4 binds a card at boot only, so
       it refuses such a card too (`builtin-driver`, S7R-02 in
       FASE4-BLUEVM-HOST.md). An unknown driver, which only libvirt's test
       driver leaves, is no reason. This one comes first, because the user
       cannot repair it.
    2. `boot_vga is True`, the same rule as Phase 4's guard code `boot-vga`.
    3. `iommu_status` is not IOMMU_READY.

    The texts for the first two are in section 3.9.
  - `vms` has every VM with a `<hostdev>` for one of the functions, in its
    stored XML or in the XML of a running VM (gui-18). It is for a note only
    (section 3.4), so a VM whose XML libvirt does not give is left out.
- **Host memory**, in this fixed order:
  1. `hfs` gives `/proc/meminfo` `MemTotal` through
     `provisioning.meminfo_value_kib` (source "meminfo").
  2. `conn.getInfo()[1] * 1024` (source "nodeinfo"). [V] The test driver
     returns MiB.
  3. None.

  [S] On Linux, libvirt's node info reads the same MemTotal.
- **Topology.** The `topology` argument when given (tests, T-12), else
  `HostTopology.from_conn(conn, hostfs=hfs)`. A ValueError gives
  `topology_error`.
- **Pools.** `conn.listAllStoragePools(VIR_CONNECT_LIST_STORAGE_POOLS_ACTIVE)`,
  then `UUIDString()`, `info()` and the parsed pool XML (type, target path).
  There is no `refresh()`, so the free space is that of the last one, and an
  inactive pool is neither listed nor started.
- **Networks.** `conn.listAllNetworks()`, then `name()` and `isActive()`. The
  wizard never starts a network.
- **virtio-win hint.** `VIRTIO_WIN_HINT` when `hfs` exists and
  `hfs.exists(VIRTIO_WIN_HINT)`.

**`refresh_pools(conn)`** (POOL-1) comes before it. libvirt measures the free
space of a pool, and looks for new and deleted files in it, only at a refresh.
virt-manager asks for one when it connects ([S]
virtManager/object/storagepool.py). Without another one, the wizard would show
the free space of that time until virt-manager is started again, also after the
user has made room for the disk. Upstream's own dialog for a new VM refreshes
the default pool for this number too ([S] virtManager/device/addstorage.py:75).

- **What it does.** libvirt reads the folder of the pool and the header of each
  file in it again. Nothing in the folder changes.
- **Which pools.** The active ones of the types `dir` and `fs`, one after the
  other. The third type that can hold a new disk, `netfs`, is a network share.
  When its server is gone, a refresh waits without an end: NFS tries again for
  ever unless the mount says otherwise ([D] nfs(5)), and libvirt sets no limit
  either. libvirt also keeps the pool locked meanwhile, so whatever else reads it
  waits too, also another window of virt-manager. `info()` alone does not touch
  the share and answers at once. So such a pool keeps its old number until
  somebody refreshes it in Connection Details > Storage.
- **Errors** are only logged, and the wizard goes on with the old number. libvirt
  refuses a refresh while the pool has a job, for example while somebody makes a
  volume in it. When it cannot read the folder, it stops the pool, as it does
  when virt-manager connects. The facts do not have that pool any more then.
- **On a remote connection** the same rules hold: libvirt works on that host.
- **Who calls it.** The workers of the window, right before
  `gather_host_facts()` (section 5.5). `check_page()`, `build_preview()` and
  `create_vm()` never refresh a pool.
- **Limit.** A pool of the type `dir` can also be on a network share: one that
  the host itself has mounted. While its server does not answer, the worker
  waits, the window shows the spinner, and the user can cancel. virt-manager
  refreshes that pool when it connects, so with a server that was gone before,
  the connection does not open at all ([S] virtManager/connection.py).

What this says about libvirt was read in its installed storage driver, version
12.6.0 ([S] `storagePoolRefresh()`, `storagePoolGetInfo()`). Nobody has seen it
with a real pool yet (section 9 item 22).

### 3.4 Choices and page checks

```python
class WizardChoices:
    name: str = DEFAULT_VM_NAME
    memory_profile: str = PROFILE_DEFAULT      # or PROFILE_BALANCED, MEMORY_CUSTOM
    custom_gib: int | None = None
    cpu_strategy: str | None = None            # None = plan_cpus' automatic choice
    max_vm_cores: int | None = None
    install_iso: str | None = None
    virtio_win_iso: str | None = None
    disk_mode: str = DISK_NEW
    pool_name: str | None = None
    pool_uuid: str | None = None               # PoolInfo.uuid when the pool was chosen (SAF-24)
    volume_name: str | None = None
    disk_gib: int | None = None                # None = suggest_disk_gib(pool)
    disk_path: str | None = None               # DISK_EXISTING
    disk_growth_ack: bool = False              # SAF-05 tick on the media page
    disk_shared_ack: bool = False              # SAF-08 tick on the media page
    gpu_address: PCIAddress | None = None
    looking_glass: bool = True
    lg_width: int = 1920
    lg_height: int = 1080

class Problem:
    page: str; field: str | None
    severity: str      # "error" blocks Forward/Create, "warning" is shown
    message: str       # translated

class CPUOption:
    strategy: str; plan: CPUPlan; recommended: bool; label: str   # translated label

class DiskUsers:              # defined in diskusers.py, importable here
    names: list[str]          # VMs that use the path, under any of its names
    running: list[str]        # those of them that are active
    is_backing_file: bool     # backing file of a pool volume, or of a VM's disk

def suggest_vm_name(conn) -> str
def suggest_volume_name(conn, pool_name, vm_name) -> str
def suggest_disk_gib(pool: PoolInfo) -> int
def max_memory_gib(choices, facts) -> int | None         # None = unknown host memory
def memory_plan(choices, facts) -> MemoryPlan            # raises ValueError
def cpu_options(topology, max_vm_cores=None) -> list[CPUOption]
def cpu_plan(choices, facts) -> CPUPlan                  # raises ValueError
def disk_users(conn, path, *, fresh=False) -> DiskUsers  # from diskusers.py
def check_page(conn, page, choices, facts, results=None) -> list[Problem]
def gpu_vm_texts(gpu: GPUChoice) -> list[str]            # translated notes
```

**Local paths (SAF-23).** `check_page` has no HostFS argument. It checks
local paths with `os.path`/`os.stat` on the real path, as `profile.py` does,
so a test uses the same real `tmp_path` paths for `check_page` and for
`build_preview`. On remote connections only pool volumes are accepted.
`build_preview` stays the authoritative check.

**`suggest_vm_name`** returns `DEFAULT_VM_NAME` when it is free. Otherwise it
returns `generate_name(DEFAULT_VM_NAME, lambda n:
check_libvirt_collision(conn.lookupByName, n), start_num=2)`, which gives
`win11-nvidia-2` and so on.

**`suggest_volume_name`** returns `<vm>.qcow2` or `<vm>-N.qcow2`. It checks
collisions with `pool.storageVolLookupByName` only. It never refreshes the
pool and never builds a `StorageVolume` on it, because assigning a pool to a
`StorageVolume` starts an inactive pool ([S] virtinst/storage.py:197-209 and
:527-530; T-13).

This qualification covers blueVM's own code only. The upstream storage
browser, in which the user chooses a file of a storage pool (section 5.4),
embeds `vmmHostStorage`, which offers pool start, stop and delete, and volume
add and delete. virt-manager itself refreshes pools on connect (SAF-22). The
wizard has libvirt refresh them before it reads the facts (`refresh_pools()`,
section 3.3), and virt-manager the pool of a new disk after Create (section 5.5).

**`suggest_disk_gib(pool)`** (SAF-05).
- `room = pool.available // GiB - HOST_DISK_RESERVE_GIB`.
- The result is `max(MIN_DISK_GIB, min(DEFAULT_DISK_GIB, room))`.

On a pool with 110 GiB free it suggests 90 GiB. On a pool with 60 GiB free
it suggests 64 GiB, which is above `room`, so the media page shows the
growth error until the user lowers the size or ticks the box.

The media check and the preview ask libvirt for the free space of the pool
(`virStoragePool.info()`), as Create does, and do not use the older number of
the host facts. The answer is as new as the last refresh, and the window
refreshes the pools before the preview. So Create refuses a size that the
preview accepted only when libvirt has another number since then. The folder of
the pool is read at that moment too, so the planned path is the one that the
volume will get.

**`cpu_options`**: as v1.
- It tries `plan_cpus(topology, max_vm_cores, strategy)` for
  `STRATEGY_HYBRID`, `STRATEGY_L3` and `STRATEGY_DEFAULT`, and keeps those
  that do not raise.
- `recommended` marks the strategy that `plan_cpus(topology, max_vm_cores)`
  picks on its own.
- On the reference 5500GT only "default" exists: 10 vCPUs on CPUs 1-5 and
  7-11, and the host keeps 0 and 6.

**`memory_plan`**: as v1.
- A profile in `PROFILE_VM_GIB` uses `plan_memory(profile,
  host_total_kib=facts.host_memory_kib)`.
- `MEMORY_CUSTOM` uses `plan_memory(PROFILE_DEFAULT, vm_gib=custom_gib,
  host_total_kib=...)`.
- Both also pass `overhead_kib`, what QEMU itself needs as the start hook
  counts it for the installation (`qemuhook.overhead_kib()`): 512 MiB, the
  16 MiB that libvirt gives the emulated display, and the shared memory of the
  chosen Looking Glass resolution. So the wizard refuses exactly the sizes that
  the hook would refuse at every start with `host-too-small`, because less than
  4 GiB would stay for the host (gui-2). The two take the numbers from one
  place, and a test compares them.
- The error names the largest size that works, `max_memory_gib()`: "The host
  has %(total)s GiB of memory. %(vm)d GiB for the VM and about %(qemu)d MiB for
  QEMU would leave it less than the %(min)d GiB it needs. Choose %(max)d GiB or
  less." It is the upper end of the number field too. The reference host with
  30.7 GiB can give 26 GiB, so both profiles stay allowed there.
- A host that cannot even give the 4 GiB of Windows 11 gets the error "The host
  has %(total)s of memory. That is too little for Windows 11 in a VM: Windows
  needs %(windows)d GiB, the host %(min)d GiB and QEMU about %(qemu)d MiB."

**`disk_users(conn, path)`** (SAF-08) is in `virtinst/bluevm/diskusers.py`
since slice W1b, because Start Over (section 4.8) needs the same search and
`provisioning.py` cannot import `wizard.py`. `wizard.disk_users` and
`wizard.DiskUsers` are the same objects. It fills its three fields as follows:
- `names = DeviceDisk.path_in_use_by(conn, path)`, which follows backing
  chains, and the VMs with `path` in an argument of `<qemu:commandline>`. For
  libvirt that is no disk. The argument can have any form, so only its text is
  searched, and a longer path that contains this one counts too;
- `running` = the names whose `conn.lookupByName(name).isActive()` is true.
  A name that no longer resolves is skipped;
- `is_backing_file` = `path` is in `DeviceDisk.get_volmap(conn)`, or libvirt
  names it behind a disk of a VM: in `<backingStore>`, `<dataStore>` or
  `<mirror>`, by its path or by pool and volume. libvirt adds these elements
  to the XML of a running VM, and keeps those that a stored XML has. That VM
  is not in `names`: after a shutdown its XML may not name these files any
  more, although its image still needs them, so "Shut the VM down" would be
  wrong advice. Each `<disk>` is parsed on its own: virtinst's etree backend
  writes some metadata of other programs, such as Unraid's
  `<vmtemplate xmlns="unraid">`, as invalid XML, and one VM with it must not
  block the media page and Create.

`path_in_use_by` and `get_volmap` compare only the text of a path. So
`disk_users` asks for every name that a VM or a backing file has for the same
file: with extra slashes, and on a local connection also through a link. It
adds the VMs that name the image by pool and volume, because such a disk has
no path while the volume is missing or the pool is inactive.

The images that are built on `path` can lead back to one of them: a broken
image can do that, and so can the old and the new lists of `fresh` together
(see below). Upstream's search never ends then, because its guard looks for a
volume in a list of paths ([S] virtinst/devices/disk.py:345-350). `disk_users`
follows the chain itself first, and leaves `path_in_use_by` out for such a loop.
`is_backing_file` is true then, so no caller uses or deletes the image.

A libvirtError of the search is raised: no answer does not mean that nobody
uses the image. `storageVolLookupByPath` in `volume_at()` hides its error, so it
is asked only about a path whose form depends on the answer, never about one
that is absolute and normal already.

The search reads the lists of VMs, pools and volumes that the connection has
(`fetch_all_*()`): on a vmmConnection backend those of virt-manager, in tests
those of the static fixture (T-11). They have two gaps:
- They can be old. virt-manager reads the volumes of a pool again only after an
  event of that pool, such as a refresh, which upstream asks for whenever it has
  made a volume. So an overlay that another program made can be missing. The
  wizard's own refresh (section 3.3) is such an event too, but virt-manager
  handles it in the GTK thread, so the worker that asked for the refresh can
  still see the old list.
- Upstream only logs a libvirt error while it makes them, and leaves out what it
  could not read.

The page checks and the preview use these lists, because the wizard searches at
every page check. The last check of Create (section 3.10) and Start Over
(section 4.8) must not rely on them. With `fresh=True` the search also asks
libvirt for all VMs, pools and volumes at that moment, and raises every error.
Who is in either list counts. A running VM is read twice: as it runs, and as it
is stored for its next start. The VMs are read last: there can be many volumes,
and a VM that another program defines while they are read is still found.

One volume that libvirt lists but cannot describe ends the search with
`fresh=True`. A file that was deleted by hand does that until its pool is
refreshed ([S] libvirt 12.6.0 has the error "no storage vol with matching path";
[U] with a real storage driver, section 9 item 21). It can easily happen:
upstream makes an autostarted pool of the folder of a chosen ISO ([S]
virtinst/diskbackend.py:138-166), and that can be the download folder. The
search does not pass over such a volume, because it can also be an overlay on an
unplugged disk. The refresh before the preview takes such a file off the list
(POOL-1). So it stops Create only when it was deleted after that, or when its
pool is a network share. In the first case the next click on Create works
(section 3.10). Start Over refreshes nothing (POOL-N1). So the texts of both say
how to go on.

**`check_page` rules.** Every page check is also re-run by `build_preview`,
so the acknowledgements are enforced without GTK (W-D20).

| Page | Errors | Warnings |
|---|---|---|
| host | `facts.conn_problem`; an ERROR in any of `CREATE_BLOCKING_CHECKS`; `facts.ready_gpus` empty ("No NVIDIA GPU is ready for passthrough. The lines below say why."; the page goes on with each GPU and its reason, and further down with the Host Check result when there is no NVIDIA GPU at all); results missing | none (the page lists non-OK results itself) |
| resources | `memory_plan`/`cpu_plan` ValueError; a name that fails `VM_NAME_RE` ("Use only letters, digits, dots, hyphens and underscores."), is "." or "..", or is longer than `MAX_VM_NAME_CHARS`; `Guest.validate_name(conn, name)` ValueError (invalid or in use; the message suggests `suggest_vm_name`) | `MemoryPlan.warnings`, `CPUPlan.warnings`, unknown host memory |
| media | A missing Windows or virtio-win ISO; the same file used twice (`diskusers.same_file()`: also with extra slashes, and on a local connection through a link); every error of section 3.5, also about the content of an ISO. **New disk:** no pool selected; the pool is not in `facts.pools`; its UUID differs from `choices.pool_uuid`; the volume name breaks the same rules (at most `MAX_VOLUME_NAME_CHARS`) or exists (`storageVolLookupByName`); a VM or an overlay still names the planned path (`disk_users`); size < 1; size > `room` without `disk_growth_ack` (SAF-05). **Existing disk:** a running VM uses the path; the path is the backing file of another volume; other VMs use it and `disk_shared_ack` is not set (SAF-08). | Size < `MIN_DISK_GIB`. Size > `room` with the tick: the numbers again. Default pool: "This pool is usually on the same file system as the host system. As Windows fills its disk, the host has less space." Existing disk, always: "Windows Setup can erase everything on %(path)s." Other VMs use it and the tick is set: their names. A virtio-win ISO that does not look like one (section 3.5). |
| gpu | No GPU chosen; the chosen GPU is not ready; an LG resolution not in `LG_RESOLUTIONS` | The readiness of the chosen GPU's functions (section 4.7) as text, with the hand-off of section 3.9. This never blocks Forward: the VM can be created before the host is prepared. |
| summary | every `build_preview` problem | every `build_preview` warning |

**Other VMs with the card** (gui-18) are no problem of a page: several VMs can
have one card, and only a running one holds it. The GPU page and the summary
show a note for each of them, `gpu_vm_texts()`: "The VM %(name)s uses this card
too. Only one of them can run at a time.", and "It runs now." after it while the
VM runs with the card.

The texts for the existing-disk errors are:

- **Running:** "The VM %(names)s is running and uses %(path)s. Writing Windows
  onto that disk would corrupt it. Shut the VM down or choose another
  disk."
- **Backing file:** "%(path)s is the backing file of another disk image.
  Windows Setup would corrupt every image built on it."
- **Shared, not ticked:** "The VMs %(names)s also use %(path)s. Windows Setup
  can erase that disk, and then these VMs lose their data. Tick 'Use this
  disk anyway' only if you are sure."

For a new disk whose planned path is in use, for example because a volume was
deleted while a VM still names it:

- **VM:** "The VM %(names)s already uses %(path)s, so both VMs would have the
  same disk. Choose another name for the new VM or its disk volume, or remove
  that disk from the VM %(names)s first."
- **Overlay:** "%(path)s is the backing file of another disk image, which
  would then be built on the new disk. Choose another name for the new VM or
  its disk volume."

The growth error reads: "The pool '%(pool)s' has %(free)s free. A disk of
%(size)d GiB can grow until less than %(reserve)d GiB is left for the host, and
then the host system and the VM stop working properly. Choose at most %(max)d
GiB, or tick 'I understand that this disk can grow until it fills this
computer's storage'."

### 3.5 Storage safety (SAF-01, W-D16)

```python
def storage_problems(conn, path, role) -> list[Problem]    # role: "disk", "windows", "virtio-win"
def guest_storage_problems(guest, is_remote) -> list[str]  # after a build; also in create_vm
```

In v1, every storage path must be a regular file or a file volume. The disk
check is the one that matters for safety. The ISOs follow the same rule
because v1 has no use for host devices as optical media.

**`storage_problems` (the media page).**
1. Look the path up with `conn.storageVolLookupByPath(path)`. When it is a
   volume, an error is raised when `vol.info()[0] != VIR_STORAGE_VOL_FILE`.
   The text names the volume kind: block device, directory, network,
   network directory or ploop. A file volume that is a host device
   (`diskusers.is_host_device()`) is an error too: a directory pool lists a
   link to a device, and a device node, as file volumes.
2. On a remote connection, a path that is not a volume is an error ("On a
   remote connection, the path must be a volume of an active storage
   pool.").
3. For a local path outside the pools:
   1. Compute `real = os.path.realpath(path)`.
   2. It is an error when `real` starts with `/dev/`.
   3. It is an error when `os.stat(real)` raises ("was not found or cannot
      be read").
   4. It is an error when the stat shows a block device, a character device,
      a directory, or anything that is not a regular file.
4. **The content of an ISO** (gui-17), on a local connection only and when
   steps 1 to 3 found nothing. The page reads the primary volume descriptor of
   the image: 2048 bytes at byte 32768 (ECMA-119), which each ISO of Windows 11
   and of virtio-win has. In the ISO files of the owner, Windows 11 26H2 and
   virtio-win 0.1.302, the size that it names is exactly that of the file.
   1. It is an error when the "CD001" is missing. An ISO image inside a qcow2
      file is refused too, although `profile.py` accepts it.
   2. It is an error when the descriptor names more bytes than the file has:
      the download ended too early.
   3. In the Windows field it is an error when the volume name begins with
      "virtio-win".
   4. In the virtio-win field another volume name is a warning, because the
      drivers can come in an ISO that the user made. The text is another one
      for the name of a Windows ISO: one that begins with `CCCOMA_` or
      `SSS_X64`, or has `X64FRE` in it.

   A file that blueVM cannot read is no problem of this step: QEMU has to read
   it, and libvirt often gives the files of its pools to root alone. The step
   runs where the other three do, on Forward, for the preview and after a button
   has filled an ISO field (section 5.4), and not while the user writes the path.

The texts:

- **Disk:** "'%(path)s' is a disk or partition of this computer, not a disk
  image. Windows Setup could erase it, and with it Fedora, a native Windows
  installation or the shared EFI system partition. blueVM uses disk image
  files and file volumes only; dedicated disks are not supported yet."
- **ISO:** "'%(path)s' is a device, not an ISO image file. blueVM attaches
  ISO image files and file volumes only."
- **Volume of another kind:** "The storage volume '%(path)s' is a
  %(kind)s volume. blueVM uses file volumes only, so that Windows Setup never
  writes to a disk or partition of this computer."
- **No ISO:** "'%(path)s' is not an ISO image."
- **Incomplete ISO:** "'%(path)s' is incomplete: %(missing)s of %(total)s are
  missing. Download it again."
- **virtio-win in the Windows field:** "'%(path)s' is the virtio-win ISO with
  the drivers, not the Windows 11 ISO. It belongs in the field 'virtio-win
  ISO'."
- **Windows in the virtio-win field:** "'%(path)s' looks like the Windows ISO,
  not like the virtio-win ISO. Choose the virtio-win ISO: without its storage
  driver, Windows Setup cannot see the disk of the VM."
- **Another ISO in the virtio-win field:** "'%(path)s' does not look like the
  virtio-win ISO. If it has no virtio storage driver, Windows Setup cannot see
  the disk of the VM. The virtio-win ISO has that driver."

**`guest_storage_problems(guest, is_remote)`** is the authoritative check. It
runs after every build in `build_preview`, and in `create_vm` right before
`defineXML`. For each disk device of the built guest, it is a problem when:
- `disk.type != DeviceDisk.TYPE_FILE`, or
- the source path is a host device (`diskusers.is_host_device()`): it is under
  `/dev`, also with extra slashes. On local connections that is tested after
  `os.path.realpath`, and a device node elsewhere counts too.

[V] A block volume gives `type == "block"` (`final_probe.out`), so this
catches anything `profile.py` accepts that the page check missed, for example
a path that became a block device in between.

**At every start**, the start gate's `start-disk` items apply the same rule
to the stored XML (section 4.7).

**Documented limits.** The first three hold for Start Over too (section 4.8):
- An overlay outside the active pools that uses an image as its backing file is
  detected only through the XML of its VM, so normally only while that VM runs
  (section 3.4). The same goes for an overlay that another program put into the
  folder of a pool, until that pool is refreshed ([D] libvirt), and for one on an
  unplugged disk, from the next refresh on: libvirt then takes it off the list or
  stops its pool. The wizard refreshes (section 3.3), and so does each start of
  virt-manager.
- Links on a remote host cannot be followed, so a VM that names an image
  through one is not detected there. The same goes on this computer for a link
  in a folder that the user who runs virt-manager may not search.
- An argument of `<qemu:commandline>` is searched only for the path itself and
  for the names that a disk or a backing file has for the image. Any other link
  or spelling in it, such as a doubled comma or slash inside the path, is not
  detected.
- The media page and the preview do not detect a disk that a running VM has only
  in its stored definition, for its next start, nor what the lists of the
  connection miss (section 3.4). Create finds both before it makes anything
  (section 3.10).
- An image file can hold data that Windows Setup erases. The summary and the
  Create confirmation say so for every existing disk.
- A refresh also renews the format that libvirt reports. When the guest of a raw
  volume wrote a qcow2 header into it, `profile.py` refuses that volume only
  until the next refresh. After it, the volume counts as a qcow2 image and gets
  the checks of one (docs/ARSITEKTUR.md).

### 3.6 Path access (QEMU must be able to read the disk and ISOs)

```python
class AccessProblem:
    path: str; user: str; dirs: list[str]     # folders QEMU's user cannot search, outermost first

class AccessFixResult:
    user: str | None
    fixed: list[str]                          # folders passed to the fixer that it did not report
    errors: dict[str, str]                    # folder -> error text from the fixer
    skipped: list[str]                        # folders left out because they are in ignored_dirs

def find_access_problems(conn, paths, *, checker=None) -> list[AccessProblem]
def fix_access(problems, *, ignored_dirs=(), fixer=None) -> AccessFixResult
```

`checker` and `fixer` are keyword-only (T-09).

- **One check for both windows (gui-10).** `AccessProblem` and
  `find_access_problems` are in `provisioning.py`, because the start check asks
  the same for every file of the VM (section 4.7, `start-access`). The wizard
  and the Setup tab share `fix_access`, its question and its record.
- **The checker.** `checker` defaults to `DeviceDisk.check_path_search`.
  - It reads the real filesystem with `os.stat` and `getfacl`.
  - It returns nothing on remote connections, on unprivileged QEMU, and for
    URLs and network volumes ([S] disk.py:244-286).
  - On remote connections `find_access_problems` returns `[]` without
    calling it.
  - In the wizard it runs for both ISOs and for the disk path: an existing
    image, or the planned volume path (pool target path plus volume name).
  - Tests always inject `checker`. An autouse fixture makes the real one fail
    the test (section 6.1). On the fake `qemu:///system` the baselabel is
    root/0 and the uid-0 skip is off in the test suite ([V] probe1), so the
    real checker would read the host.
- **The fixer.** `fixer` defaults to
  `diskbackend.set_dirs_searchable(dirs, user)`.
  - `fix_access` drops the folders in `ignored_dirs` itself (W-D20). It
    passes the remaining folders of all problems, deduplicated in order, with
    the problems' user, in one call.
  - The upstream fixer behaves exactly like this ([S]
    diskbackend.py:262-305):
    1. It runs `setfacl --modify user:<user>:x <folder>` on each folder,
       outermost first.
    2. After the first setfacl failure, it uses `chmod o+x` for that folder
       and every folder after it.
  - The fixer runs only after the confirmation in section 5.6.
- **Recording (SAF-14).**
  - The wizard keeps every `AccessFixResult.fixed` folder of the session.
  - `create_vm` writes them into the new record as
    `<access-fix dir="..." user="..."/>`. The Setup tab adds the folders that
    it opens to the record of the VM (`with_access_fixes`).
  - The Setup tab lists them with the undo commands for both methods,
    because upstream's fixer does not report which one it used per folder:
    `setfacl -x user:<user> <folder>`, and `chmod o-x <folder>` if
    `ls -ld` shows that others can now search it.
- **Ignored folders.** A folder in upstream's `perms-fix-ignore` list keeps
  its access warning on the summary page. Only the fix offer is suppressed,
  so the user still learns why the first start will fail. The Setup tab does
  not read the list: there the button waits for a click, and nothing asks by
  itself.
- **Remote connections** never get an access check or a fix offer.

### 3.7 Connection gate (wizard-owned; W-D12)

`facts.conn_problem` is set when:

- **the connection is not QEMU:** "blueVM creates QEMU/KVM VMs. Connect to
  qemu:///system." The fixture URI without `fakeuri` is a `test:///`
  connection and tests this case (T-20).
- **the connection is QEMU but not privileged** (`is_qemu_unprivileged()`, for
  example qemu:///session): "PCI passthrough of the GPU needs the system
  libvirt daemon (qemu:///system). This connection is a user session."

v1's "connection is not active" case is gone from the pure code (T-21). The
GTK layer opens the wizard only for an active `vmmConnection`, as the
existing menu handler does.

Remote privileged connections pass (O-W20), with these notes:
- storage comes from pools only;
- host files are not read;
- every start needs the user's acknowledgement that the host keeps its
  display, disks and input (section 4.7).

### 3.8 Preview

```python
class NewVolume:
    pool_name: str; pool_uuid: str; name: str; gib: int; path: str   # planned path
    available: int                    # free bytes of the pool when it was planned

class CreatePreview:
    choices: WizardChoices            # copy taken at preview time
    options: ProfileOptions           # install options (setup_display=True); disk_path None for a new volume
    memory: MemoryPlan
    cpu: CPUPlan
    gpu: GPUChoice
    new_volume: NewVolume | None
    disk_users: DiskUsers | None      # DISK_EXISTING
    install_xml: str | None           # guest.get_xml() of the install build (without the planned disk)
    guest_warnings: list[str]         # BlueVMGuest.warnings
    warnings: list[str]               # memory + cpu + guest + wizard warnings, in that order, deduplicated
    resources_text: list[str]
    disk_text: list[str]              # SAF-05/SAF-08 statements about the disk
    install_only_text: list[str]      # devices present only during installation
    final_change_text: list[str]      # describe_finalization(plan_finalization(...))
    kept_text: list[str]              # devices that stay
    readiness: list[GateItem]         # "Before the first start" (W-D19)
    unguarded_start: bool             # SAF-03: provisioning.start_paths_unguarded()
    host_items: list[CheckResult]     # other relevant non-OK Host Check results
    access_problems: list[AccessProblem]
    problems: list[Problem]           # errors; Create is disabled while any exist

    can_create -> bool                # not problems

def build_preview(conn, choices, facts, results, *, checker=None, hostfs=None) -> CreatePreview
```

`build_preview` runs these steps:

1. **Page checks.** It runs `check_page` for the resources, media and GPU
   pages. Their errors become `problems`, and their warnings join the
   wizard warnings of step 7.
2. **Plans.** It computes the memory, CPU and GPU plans. Each ValueError
   becomes a `Problem` on the page that owns the choice.
3. **Options.** It builds
   `options = ProfileOptions(gpu.passthrough_addresses, memory, cpu, name,
   looking_glass, lg_width, lg_height, setup_display=True, network=True,
   disk_path=<existing path or None>, install_iso, virtio_win_iso)`.
4. **Build.** It calls `guest = build_guest(conn, options)`.
   - A ValueError becomes **one** summary problem that carries the profile
     message. That message already names the path and its role (T-21; v1's
     per-role rebuilds are gone).
   - If the build succeeds, `guest_storage_problems(guest, facts.is_remote)`
     adds its problems (SAF-01).
5. **Install-to-final difference.** It calls
   `provisioning.plan_finalization(guest, provisioning.new_record(guest,
   options))` and `provisioning.describe_finalization()` (section 4.9). This
   is the same planner that finalisation uses (W-D6).
6. **Disk text.**
   - For a new volume: "A new %(gib)d GiB qcow2 volume '%(name)s' in pool
     '%(pool)s'. It grows as Windows writes, up to %(gib)d GiB." Plus the
     default-pool note of section 3.4.
   - For an existing disk, always: "Windows Setup can erase everything on
     %(path)s." Plus the other users when the tick is set (SAF-08).
7. **Warnings**, in this order, deduplicated:
   1. `memory.warnings`;
   2. `cpu.warnings`;
   3. `guest.warnings`;
   4. the wizard warnings: the page-check warnings, unknown host memory, and
      access problems ("the first start fails until QEMU can read %(path)s").
8. **Readiness (W-D19, SAF-09).**
   `readiness = provisioning.readiness_items(conn, guest, results,
   hostfs=hostfs)`. These are the start checks that can be known before
   Create: connection, networks of the VM's interfaces, PCI functions
   (driver, class, boot VGA), huge pages, disks and USB hostdevs (section
   4.7).
   - The summary lists them under "Before the first start". An ERROR there
     does not block Create.
   - When readiness has any ERROR, the summary says: "You can create this VM
     now, but it cannot start until these are fixed:".
9. **Unguarded starts (SAF-03).**
   `unguarded_start = provisioning.start_paths_unguarded(guest, results)`.
10. **Host items.** `host_items = provisioning.relevant_results(results,
    gpu.passthrough_addresses)`, keeping status ERROR or WARNING and leaving
    out the ids already covered by readiness.
11. **Access.** `access_problems = find_access_problems(conn, [iso, virtio,
    disk_path or the planned volume path], checker=checker)`.

**Example resource lines** for the reference choices. The real text is
translated and uses named placeholders.

- "Memory: 24 GiB for Windows, in 2 MiB huge pages (12,288 pages), locked
  while the VM runs. The host keeps about 7.0 GiB."
- "CPU: 10 vCPUs (5 cores, 2 threads each) on host CPUs 1-5,7-11. The host
  and QEMU keep CPUs 0,6."
- "GPU: GeForce RTX 3070 Ti at 0000:01:00.0, with its audio function
  0000:01:00.1." After it comes the note of section 3.4 for each other VM that
  has the card.
- "Disk: a new 90 GiB qcow2 volume 'win11-nvidia.qcow2' in pool 'default'.
  It grows as Windows writes."
- "Display: Looking Glass at 1920x1080 (32 MiB shared memory)."

**Example "Before the first start"** on the reference host before Phase 4:
- **ERROR**: "The host driver nouveau uses the GPU function 0000:01:00.0", with
  the name of the card as its title and the hand-off text of section 3.9.
- **WARNING**: "The host has 0 bytes free in huge pages; the VM needs 24 GiB",
  with the text of section 4.7.

When `unguarded_start` is true and readiness has a `start-gpu-driver` ERROR,
the summary adds this warning (SAF-03): "Start this VM only with blueVM's
Start button. virt-manager's Run button, virsh and autostart skip blueVM's
checks. While the host driver uses the GPU, a start from there can freeze
the desktop."

### 3.9 GPU hand-off text (the section v1 referred to but did not contain)

```python
def gpu_handoff_text(results, address, driver, created=False, host_usb=False) -> str
```

- **When the card has a USB controller** that is not on vfio-pci (`host_usb`,
  section 4.7), neither a command nor a restart helps, so nothing below
  applies: "This card has a USB controller of its own, which some cards use
  for a USB-C port. The host takes the controller at every boot, so a restart
  does not help, and blueVM cannot give such a card to a VM yet. Take this
  card out of the VM: in the VM details, remove every PCI device whose address
  starts with %(slot)s." (S7N-01 in FASE4-BLUEVM-HOST.md)
- **When Host Check can help.** The text applies when Host Check has a result
  whose id ends with `:<function address>` for a function of the GPU slot (for
  example Phase 4's `gpu-binding:<addr>`), and that result carries advice or
  an `action` (read with `getattr(result, "action", None)`). It reads: "The
  host driver %(driver)s uses the NVIDIA card. The Host Check shows how to
  change that: %(advice)s"
- **Otherwise:** "The host driver %(driver)s uses the NVIDIA card. Before the
  VM can start, the card must be bound to vfio-pci when the computer boots, so
  that the host desktop never uses it. To set this up, run 'sudo bluevm-host
  setup-vfio' in a terminal on the host, then restart the host. The blueVM
  guide explains the step in 'Prepare the GPU for the VM'. The VM can be
  created without it, but it cannot start."
- **In the start check** (`created`) the VM exists, and the entry says itself
  what is wrong with each function: "Run 'sudo bluevm-host setup-vfio' in a
  terminal, then restart the computer. The blueVM guide explains the step in
  'Prepare the GPU for the VM'." The dialog of Start has room for this text,
  and not for the long one (gui-9).
- **No button.** Both windows only name the command and the guide. Nothing in
  them runs `setup-vfio`: Phase 4 keeps `GUI_ACTIONS["setup-vfio"]` False until
  the command was verified on the hardware (H-9).
- **Boot VGA** (the GPU is not offered): "The firmware uses this GPU for its
  boot display, so it must stay with the host. Make the integrated GPU the
  primary display in the firmware setup, then check again."
- **USB controller** (the GPU is not offered): "This GPU has a USB controller
  of its own, which some cards use for a USB-C port. The host takes the
  controller at every boot, so blueVM cannot give this GPU to a VM yet. The VM
  needs an NVIDIA GPU without a USB controller." The Host Check result
  `gpu-iommu:<addr>` of such a GPU is a WARNING with the same sentences.

W6 writes the guide section "Prepare the GPU for the VM" (in
`docs/PANDUAN-WIZARD.md`). It states:
- the goal: the card is bound to vfio-pci at boot;
- that `sudo bluevm-host setup-vfio` (Phase 4 S5) does it, as the text above
  says;
- the current fact: on hosts where nouveau or nvidia binds the card at boot,
  the VM can be created but not started until this command has run and the host
  was restarted.

Manual commands for that step (modprobe.d and initramfs) go into the guide
only after a host-safety review approves them, because they change the
host's boot configuration (CLAUDE.md). PROGRESS records the same fact.

### 3.10 Create

```python
class CreateResult:
    name: str; uuid: str; volume: provisioning.CreatedVolume | None
    warnings: list[str]; notices: list[str]

class CreateError(Exception):
    message: str          # translated summary
    details: str          # libvirt/virtinst text
    leftovers: list[str]  # translated lines naming what could not be removed

def create_vm(conn, preview, *, meter=None, now=None, access_fixes=()) -> CreateResult
```

`create_vm` runs inside a `vmmAsyncJob` (section 5.5), only after the Create
confirmation.

1. **Problems.** If `preview.problems` is not empty, it raises `CreateError`
   before any write (T-08 f).
2. **Existing disk re-check.** For DISK_EXISTING it runs `disk_users()` again,
   with `fresh=True` (section 3.4): this last check must not rest on lists that
   can be old. It raises when a user VM now runs, the path is now a backing
   file, or new users have appeared that the tick did not cover. Any exception
   of the search, here and in step 3.1, stops Create before it makes anything:
   "blueVM could not check whether another VM uses %(path)s. Nothing was created
   or changed. Click Create again. If that fails too and the details name a
   missing file, refresh its storage pool in Connection Details > Storage." The
   details have the text of libvirt. For a file that was deleted by hand a second
   click is enough: after a failed Create the window makes a new summary, and
   that refreshes the pools of the types `dir` and `fs` first (POOL-N3).
3. **New volume** (if any):
   1. Look the pool up by name. Refuse when `UUIDString()` differs from
      `preview.new_volume.pool_uuid` (SAF-24) or when `not pool.isActive()`.
      The active check comes before sub-step 3.2, because assigning an
      inactive pool to a `StorageVolume` starts it (T-13). A pool stopped
      exactly between this check and sub-step 3.2 would be started; that
      window is documented. Refuse when the pool got another folder and kept
      its UUID, because the user confirmed the path of the preview, and the
      checks are for it: "The storage pool '%(pool)s' has another folder now.
      Review the choices and create again." Refuse also when the free space of
      now needs the growth tick and it is not set (SAF-05), and when
      `disk_users(fresh=True)` finds a VM or an overlay that names the planned
      path.
   2. `vol_install = DeviceDisk.build_vol_install(conn, name, pool, gib,
      sparse=True, fmt="qcow2")`, then `vol_install.validate()`. validate()
      raises "Name ... already in use" when the name was taken meanwhile
      ([V] tests-probe:36-37), so v1's separate lookup is dropped (T-15).
   3. `vol = vol_install.install(meter=meter)`, then remember
      `CreatedVolume(pool, name, key=vol.key(), path=vol.path())`.
4. **Real build.**
   1. Set `options.disk_path = vol.path()` (or keep the existing path), then
      call `guest = build_guest(conn, options)`.
   2. If `set(guest.warnings) - set(preview.guest_warnings)` is not empty,
      raise. The message is "The checks found new problems. Review them and
      create again", followed by the new warnings.
   3. If `guest_storage_problems(guest, conn.is_remote())` is not empty,
      raise (SAF-01).
5. **Define.** `dom = conn.defineXML(guest.get_xml())`.
6. **Re-read.** `checked = provisioning.require_bluevm_domain(conn, dom)`. This
   verifies the marker that libvirt stored.
7. **Record.** `provisioning.write_record(conn, dom,
   provisioning.new_record(checked.guest, options, created_volume, now,
   access_fixes))`. The media targets come from the stored XML.
8. Return a `CreateResult`.

**Rollback** (SAF-06, T-08). Any exception after step 3 starts rolling back.
Create is all-or-nothing within the process:

1. **The VM.** If this run defined a domain (step 5 returned), call
   `provisioning.discard_vm(conn, dom, None, delete_volume=False)`.
   `discard_vm` with no record deletes only a VM without a stored record or
   with the new record Create wrote (section 4.8). Call it only on the domain
   that this run's define returned.
   - It refuses when the stored XML has no valid marker, for example when a
     wrapper stripped it.
   - Then `gone` is true only when `conn.lookupByUUIDString(uuid)` fails with
     `VIR_ERR_NO_DOMAIN`.
2. **The volume.** If this run created a volume, call `vol.delete(0)` only
   when no domain was defined, or when `gone` is true. Otherwise the volume is
   kept, because the VM that still exists, and may have been started
   meanwhile, refers to it ([V] safety_probe: `vol.delete` succeeds under a
   running domain).
3. **Existing storage.** User-chosen storage is never deleted, whatever
   failed.
4. **Leftovers.** Every failure or kept object adds a translated line, for
   example:
   - "The VM 'win11-nvidia' is still defined. Delete it in the main window."
   - "The disk volume '/var/lib/libvirt/images/win11-nvidia.qcow2' was kept
     because the VM still refers to it."
   - "The disk volume '...' could not be deleted: %(error)s".

The Create confirmation states that a failed Create deletes the volume it
made when nothing refers to it (O-W8).

**Crash windows**, where virt-manager is killed during the job:

| Moment | What remains | Recovery |
|---|---|---|
| After Fix Permissions, before Create | Folder permissions changed, not recorded | The fix confirmation showed the undo commands |
| Between creating the volume and the define | An orphan volume | No VM refers to it. The next suggested name skips it. The guide says how to delete it in Connection Details > Storage. |
| Between the define and the record write | A blueVM VM without a record | The Setup tab lists it as "no setup record" and offers "Set Up This VM" (`reset_record`, section 4.10) |

---

## 4. Pure model: `virtinst/bluevm/provisioning.py`

The module is GTK-free. Everything here works with a virtinst connection
plus a `virDomain`; GTK passes `vm.get_backend()`.

### 4.1 Namespace and XML shape

```python
PROVISIONING_XMLNS = "urn:bluevm:libvirt:provisioning:1.0"   # owner decision O-W1 (with the marker URI)
PROVISIONING_PREFIX = "bluevmprov"
RECORD_VERSION = 1
SUPPORTED_MARKER_VERSIONS = (1,)     # profile.MARKER_VERSION
MAX_ERROR_CHARS = 1000
MAX_BUILD_CHARS = 64
MAX_PATH_CHARS = 4096
```

**Construction (T-19, W-D22).** `record_to_xml` and `record_from_xml` use
`xml.etree.ElementTree`. `provisioning.py` defines no XMLBuilder or
XMLProperty, so `test_checkprops` is not affected.

**What `setMetadata` receives.** It gets unprefixed XML. libvirt adds the
namespace, and `metadata()` returns the XML unprefixed ([V] probe_meta3).
Never pass prefixed XML: [V] libvirt then stores two xmlns declarations.

```xml
<provisioning version="1" uuid="6c4f1f2e-0d5a-4a43-9a3b-2b8e8e0f6a11"
              created="2026-12-21T09:00:00Z" updated="2026-12-21T10:05:12Z">
  <install setup-video="vga">
    <media role="windows" bus="sata" target="sda" source="/var/lib/libvirt/images/Win11_24H2_x64.iso"/>
    <media role="virtio-win" bus="sata" target="sdb" source="/var/lib/libvirt/images/virtio-win.iso"/>
  </install>
  <created-volume pool="default" name="win11-nvidia.qcow2"
                  key="/var/lib/libvirt/images/win11-nvidia.qcow2"
                  path="/var/lib/libvirt/images/win11-nvidia.qcow2"/>
  <access-fix dir="/home/user" user="qemu"/>
  <step id="start-install" value="done" at="2026-12-21T09:01:40Z"/>
  <step id="boot-from-dvd" value="done" at="2026-12-21T09:03:02Z"/>
  <step id="secure-boot" value="on" at="2026-12-21T11:20:00Z" build="26100.2605"/>
  <error action="start" at="2026-12-21T09:01:39Z">internal error: ...</error>
</provisioning>
```

**How the domain stores it** ([V] probe_meta3):

```xml
<metadata>
  <bluevm:vm xmlns:bluevm="urn:bluevm:libvirt:domain:1.0" version="1" profile="default"/>
  <bluevmprov:provisioning xmlns:bluevmprov="urn:bluevm:libvirt:provisioning:1.0" version="1" ...>
    ...
  </bluevmprov:provisioning>
</metadata>
```

**Field rules (SAF-13).** `record_from_xml` raises `RecordError` for
anything else. The VM is then read-only and "Reset Setup Record" is offered.

- **Root.** The root is `provisioning`. `version` is an integer >= 1. `uuid`
  matches the UUID form. `created` and `updated` are UTC
  `YYYY-MM-DDTHH:MM:SSZ`. `adopted` is absent or `yes`.
- **`install`.** At most one.
  - `setup-video` is absent or `vga`.
  - Each `media` element has:
    - `role` in {`windows`, `virtio-win`}, each role at most once;
    - `bus` = `sata`;
    - `target` matching `^sd[a-z]{1,2}$`;
    - `source` non-empty, at most `MAX_PATH_CHARS`, without control
      characters.
- **`created-volume`.** At most one. `pool` and `name` are non-empty, at most
  255 characters, without control characters, and `name` has no `/`. `key`
  and `path` are at most `MAX_PATH_CHARS`, without control characters, and
  `path` is absolute.
- **`access-fix`.** `dir` is absolute, at most `MAX_PATH_CHARS`, without
  control characters. `user` matches `^[a-z_][a-z0-9_.-]{0,31}$`.
- **`step`.**
  - `id` matches `^[a-z0-9-]{1,40}$`, and each id appears **once**. A
    duplicate is invalid; v1's "latest wins" is dropped, because no blueVM
    writer produces duplicates.
  - For a known id, the value must fit the step's kind: action and confirm
    take `done`; report takes `on`, `off` or `unknown`; result takes `pass`,
    `fail` or `skip`.
  - An unknown id needs a value matching `^[a-z0-9-]{1,32}$`. It is kept when
    the record is rewritten (T-20).
  - `at` has the time form above.
  - `build` is allowed only on report steps: at most `MAX_BUILD_CHARS`, no
    control characters.
- **`error`.** At most one. `action` is in {`start`, `force-off`, `finalize`,
  `restore-display`, `discard`}. The text is at most `MAX_ERROR_CHARS`
  without control characters. Writers truncate and strip; readers reject.
- **Anything else is invalid**: unknown elements, unknown attributes, and
  text where none is expected. The `version` attribute must change for any
  new element or attribute.
- There are no credentials and no free text other than the error, `build` and
  the paths.

### 4.2 Record model

```python
class InstallMedia:   role: str; bus: str; target: str; source: str
class CreatedVolume:  pool: str; name: str; key: str; path: str
class AccessFix:      dir: str; user: str
class StepEntry:      step_id: str; value: str; at: str; build: str | None
class LastError:      action: str; at: str; text: str

class ProvisioningRecord:
    version: int; uuid: str; created: str; updated: str
    setup_video: str | None            # "vga" when the install XML had the setup display
    media: list[InstallMedia]
    created_volume: CreatedVolume | None
    access_fixes: list[AccessFix]
    steps: dict[str, StepEntry]
    last_error: LastError | None
    adopted: bool

    step(step_id) -> StepEntry | None
    with_step(step_id, value, now, build=None) -> ProvisioningRecord     # copy
    without_step(step_id) -> ProvisioningRecord
    with_access_fixes(fixes) -> ProvisioningRecord                       # each folder once
    with_error(action, text, now) -> ProvisioningRecord
    without_error() -> ProvisioningRecord

class RecordError(ValueError)          # malformed or invalid record (4.1)
class RecordTooNew(RecordError)        # version > RECORD_VERSION: read-only
class NotBlueVMError(ValueError)       # marker missing/invalid/newer, transient, UUID mismatch

def record_to_xml(record) -> str                       # unprefixed, stable attribute/child order
def record_from_xml(text) -> ProvisioningRecord        # parse, migrate (4.3), validate; raises RecordError
def record_from_domain_xml(domain_xml) -> ProvisioningRecord | None   # from <metadata>, for listings
def new_record(guest, options=None, created_volume=None, now=None, access_fixes=()) -> ProvisioningRecord
def adopt_record(guest, now=None) -> ProvisioningRecord
```

**`new_record`** works on the *parsed, stored* guest.

- `media` holds each cdrom disk with a source path. Its role comes from
  matching the path against `options.install_iso` and
  `options.virtio_win_iso`. Here, at the start gate and in the finalisation,
  two paths match when `diskusers.same_file()` says that they name one file:
  extra slashes do not count, and a local connection follows links.
- `setup_video` is the model of the only video device when that model is
  `vga`.
- `new_record` and `adopt_record` never create a security step entry,
  whatever the XML contains (TPM, secure loader). Security comes only from
  the user (W-D9, T-20).

**`adopt_record`** is the same function with `adopted=True` and no options.
The role is "windows" for the first cdrom with a source and "virtio-win" for
the second; others are ignored.

### 4.3 Versioning and migration

- `_MIGRATIONS: dict[int, Callable[[Element], Element]]` maps version N to a
  function that returns a version N+1 element. v1 ships it empty.
- **Call-time reads (T-20).** `RECORD_VERSION`, `SUPPORTED_MARKER_VERSIONS`
  and `_MIGRATIONS` are read at call time as module globals. They are never
  bound in default arguments, closures or dataclass defaults, so tests can
  monkeypatch them.
- **`record_from_xml`**, in order:
  1. Parse the text.
  2. Require the root `provisioning` and an integer `version` >= 1.
  3. If `version > RECORD_VERSION`, raise `RecordTooNew`.
  4. Apply the migrations from `version` to `RECORD_VERSION` in memory.
  5. Validate the result (section 4.1).
- Missing migrations or invalid content raise `RecordError`.
- **`write_record`** always writes `RECORD_VERSION`, and refuses a record whose
  `version` differs. A migrated record is written back only on the next user
  action, never just because it was read. A test counts `setMetadata` calls
  during a read (T-20).
- **A record that is too new** makes the VM read-only in the Setup tab: "This
  VM's setup record was written by a newer blueVM. This version will not
  change it."
- **An invalid record** makes the VM read-only. The only action offered is
  "Reset Setup Record" (section 4.10).

### 4.4 Store and marker check

```python
class CheckedDomain:
    guest: BlueVMGuest      # parsed from raw_xml
    raw_xml: str            # libvirt's own text of that read

def require_bluevm_domain(conn, dom, expected_uuid=None, *, secure=False) -> CheckedDomain
def read_record(conn, dom) -> ProvisioningRecord | None
def write_record(conn, dom, record, now=None) -> None
def update_record(conn, dom, change, now=None) -> ProvisioningRecord   # read, change(record) -> record, write
```

v1's `clear_record` is removed. No action needs it: reset replaces the
record, and discard removes the domain (T-21).

- **`require_bluevm_domain`**:
  1. Read `raw = dom.XMLDesc(VIR_DOMAIN_XML_INACTIVE | (VIR_DOMAIN_XML_SECURE
     if secure))`.
  2. Parse it with `parse_guest`.
  3. Raise `NotBlueVMError` with a translated reason when any of these holds:
     - `not dom.isPersistent()` ([V] CONFIG writes fail with code 55 on
       transient domains);
     - `not is_bluevm_guest(guest)`;
     - `marker_version(guest)` is not in `SUPPORTED_MARKER_VERSIONS`;
     - `expected_uuid` is set and does not equal `guest.uuid`.
  4. Return `CheckedDomain(guest, raw)`, so that the caller edits exactly what
     was checked and can roll back to libvirt's own text (SAF-12).

  `secure=True` is required whenever the XML feeds a define: finalise,
  restore, and their rollbacks. Secrets such as a graphics password then
  survive ([V] tests-probe-secure). SECURE XML is never logged or exported
  (T-06).
- **`read_record`** calls `dom.metadata(VIR_DOMAIN_METADATA_ELEMENT,
  PROVISIONING_XMLNS, VIR_DOMAIN_AFFECT_CONFIG)`.
  - libvirt error code `VIR_ERR_NO_DOMAIN_METADATA` (80, [V]) gives None.
  - It reads CONFIG, because `vmmDomain.xmlobj` is the live XML while the VM
    runs, and a CONFIG-only write does not show in live reads ([V]
    map-upstream).
- **`write_record`**:
  1. `require_bluevm_domain(conn, dom, record.uuid)`.
  2. Set `record.updated = now`. While the VM runs, drop a `last_error` of the
     action `start`: another start worked since then (gui-19).
  3. `dom.setMetadata(VIR_DOMAIN_METADATA_ELEMENT, record_to_xml(record),
     PROVISIONING_PREFIX, PROVISIONING_XMLNS, flags)`.

  `flags` is `AFFECT_CONFIG`, plus `AFFECT_LIVE` when `dom.isActive()`. [V]
  Both work on the test driver; [U] on the QEMU driver of libvirt 12.6.0. The
  marker namespace is never written.
- **`update_record`** re-reads before every change, so two clients (two
  virt-manager instances, virsh) lose at most a concurrent click. libvirt has
  no compare-and-swap for metadata; section 10 records this gap.

### 4.5 Stages and steps

```python
STAGE_INSTALL = "install"; STAGE_DRIVERS = "drivers"; STAGE_DISPLAY = "display"
STAGE_SECURITY = "security"; STAGE_FINALIZE = "finalize"; STAGE_TESTING = "testing"
STAGE_DONE = "done"
STAGES = (STAGE_INSTALL, STAGE_DRIVERS, STAGE_DISPLAY, STAGE_SECURITY, STAGE_FINALIZE, STAGE_TESTING)

KIND_ACTION = "action"; KIND_CONFIRM = "confirm"; KIND_REPORT = "report"; KIND_RESULT = "result"
VALUE_DONE = "done"
REPORT_ON = "on"; REPORT_OFF = "off"; REPORT_UNKNOWN = "unknown"
RESULT_PASS = "pass"; RESULT_FAIL = "fail"; RESULT_SKIP = "skip"
DISPLAY_LG = "looking-glass"; DISPLAY_DIRECT = "direct"

StepDef = collections.namedtuple("StepDef", "step_id stage kind modes label help_text")   # T-18
def display_mode(guest) -> str        # DISPLAY_LG when a shmem named profile.LOOKING_GLASS_SHMEM_NAME exists
def step_definitions(mode) -> list[StepDef]                    # built at call time so _() applies
```

The order of stages follows ROADMAP and the task, with security before
finalisation. There is a functional reason too: if Secure Boot or the TPM
needs a fix in the firmware menu, the OVMF setup screen is reachable only
while the emulated VGA display still exists (Looking Glass mode).

Security reports are expected to stay valid after finalisation:
- [S] `defineXML` keeps the UUID, and nothing in the define path deletes the
  NVRAM file or the swtpm state (map-upstream §6.5 point 7).
- Finalisation changes neither the firmware nor the TPM.
- That Windows reports the same values afterwards is [U] (SAF-21).

**Step catalogue** (English source texts):

| Stage | Step id | Kind | Modes | Label (help text in parentheses) |
|---|---|---|---|---|
| install | `start-install` | action | both | Start the VM for the Windows installation (gate, section 4.7; the console opens) |
| install | `boot-from-dvd` | confirm | both | Windows Setup started from the DVD (press Enter at "Press any key to boot from CD or DVD": other keys do nothing there, section 9 item 2, and the line stays only a few seconds; if you missed it, use Force Off, then Start again. If the console stays black, look at the monitor on the NVIDIA card: the firmware may show its screens there, SAF-20) |
| install | `storage-driver` | confirm | both | The disk appeared after loading the storage driver (Select location to install Windows 11 > Load Driver > Browse > the virtio-win DVD > viostor > w11 > amd64; NetKVM > w11 > amd64 the same way, for the network) |
| install | `windows-installed` | confirm | both | Windows finished installing and shows the desktop (if Windows asks for a network and finds none: Install driver > the virtio-win DVD > NetKVM > w11 > amd64) |
| drivers | `guest-tools` | confirm | both | Installed the virtio-win guest tools from the virtio-win DVD (In Windows, open the DVD drive virtio-win in Explorer and run virtio-win-guest-tools.exe.) |
| drivers | `nvidia-driver` | confirm | both | Installed the official NVIDIA driver (In Windows, download the driver for your card from nvidia.com and install it. Device Manager then shows the GPU without an error.) |
| drivers | `windows-update` | confirm | both | Installed the Windows updates and restarted Windows |
| display | `lg-host` | confirm | LG | Installed the Looking Glass host application in Windows (same version as the client on this computer. A monitor or a dummy plug must be connected to the NVIDIA card) |
| display | `lg-client` | confirm | LG | The Looking Glass client on this computer shows Windows (the client connects to the VM's SPICE address and port, which the Setup tab shows while the VM runs; the shared memory file /dev/shm/looking-glass must be writable for your user, a host preparation step that the guide describes, SAF-18) |
| display | `monitor` | confirm | direct | A monitor on the NVIDIA card shows Windows (Windows also shows the emulated display in the console window; set the NVIDIA monitor as the main display in Settings > System > Display) |
| security | `secure-boot` | report | both | Secure Boot (System Information: Secure Boot State) |
| security | `tpm` | report | both | TPM 2.0 (tpm.msc: The TPM is ready for use, version 2.0) |
| security | `vbs` | report | both | Virtualization-based security (System Information: Running) |
| security | `hvci` | report | both | Memory integrity (Windows Security > Device security > Core isolation) |
| finalize | `finalize` | action | both | LG: remove the installation DVD drives and switch off the emulated display. Direct: remove the installation DVD drives (section 4.9) |
| testing | `test-display` | result | both | Picture: Looking Glass at the chosen resolution, or the monitor |
| testing | `test-input` | result | both | Keyboard and mouse (LG: in the Looking Glass client; direct: in the console window) |
| testing | `test-audio` | result | both | Sound (LG: through the Looking Glass client; direct: HDMI/DisplayPort audio of the monitor) |
| testing | `test-network` | result | both | A web page loads in Windows |
| testing | `test-clipboard` | result | LG | Copy and paste between Windows and this computer |
| testing | `test-gpu` | result | both | A game or 3D application runs on the NVIDIA GPU (Task Manager > Performance > GPU) |
| testing | `test-restart` | result | both | Restart Windows from the Start menu; it comes back |
| testing | `test-cold-start` | result | both | Shut down Windows, then start the VM again from the Setup tab |

The security stage has one optional free-text entry, "Windows version and
build". Its value is stored as `build=` on each report written while it is
filled in.

### 4.6 Evaluation and actions

```python
ACTION_START = "start"; ACTION_CONSOLE = "open-console"; ACTION_FORCE_OFF = "force-off"
ACTION_FINALIZE = "finalize"; ACTION_RESTORE_DISPLAY = "restore-display"
ACTION_RESET_RECORD = "reset-record"; ACTION_START_OVER = "start-over"

STATE_SHUTOFF = "shutoff"; STATE_RUNNING = "running"; STATE_PAUSED = "paused"
STATE_SUSPENDED = "suspended"; STATE_STOPPING = "stopping"; STATE_CRASHED = "crashed"; STATE_OTHER = "other"

class StepView:   definition: StepDef; entry: StepEntry | None; enabled: bool
class StageView:  stage: str; title: str; steps: list[StepView]; complete: bool
class ActionView: action: str; visible: bool; enabled: bool; reason: str | None; label: str
class SetupView:
    name: str; uuid: str; state: str; active: bool
    state_text: str                              # SAF-16: explains a paused VM
    mode: str
    stages: list[StageView]; current_stage: str  # STAGE_DONE when all complete
    actions: dict[str, ActionView]
    read_only_reason: str | None
    open_items: list[str]                        # reports not "on", tests not "pass"
    result_text: str                             # SAF-19
    finalization: FinalizationPlan
    last_error: LastError | None                 # not that of a start while the VM runs (gui-19)
    banner: str | None                           # SAF-03
    display_hint: str | None                     # SAF-18: SPICE endpoint for the LG client
    access_fix_text: list[str]                   # SAF-14: undo commands
    console_after_start: bool                    # the console window has a picture

def domain_state(dom) -> tuple[str, bool]       # from dom.state()[0] and dom.isActive()
def has_emulated_display(guest) -> bool         # L2a of FASE5: a video device with another model than "none"
def evaluate(guest, record, state, active, *, record_state="ok",
             readiness=None, results=None, live_guest=None) -> SetupView
```

**States (SAF-16).** `domain_state` maps libvirt states as follows: running
and blocked give `running`; paused gives `paused`; pmsuspended gives
`suspended`; shutdown (being shut down) gives `stopping`; shutoff gives
`shutoff`; crashed gives `crashed`; anything else gives `other`. `active` is
`dom.isActive()`.

`state_text` for `paused`: "The VM is paused. A VM often pauses when the host
runs out of disk space. Free space on the host, then resume the VM in its
window, or force it off."

**Stage completion:**

- A stage is complete when every step for the display mode has an entry.
  The values that count are:
  - action and confirm: `done`;
  - report: any of on, off or unknown;
  - result: any of pass, fail or skip.
- `start-install` also counts as done when the VM is active, or when any
  later step has an entry. A start that succeeded is therefore not lost when
  the record write after it failed (T-14 a).
- `finalize` is derived from the XML, never from the record alone. It counts
  as done when `plan_finalization(guest, record)` has no changes and no
  recorded install medium is still attached. A crash between the define and
  the record write therefore still counts as finalised.
- `current_stage` is the first incomplete stage.
- Steps are enabled in the current stage and in all earlier stages, unless
  the VM is read-only. Unticking an earlier step makes its stage current
  again. Steps in later stages are shown but insensitive.

**Actions.** Every action is also refused in pure code when its condition
fails (W-D20). The table describes what `evaluate` shows.

| Action | Visible and enabled when | Confirmation |
|---|---|---|
| start | Not read-only, and the VM is inactive (`shutoff` or `crashed`). The label is "Start Windows Installation..." until `start-install` is done, then "Start VM...". | The gate, then the Start confirmation (section 5.6) |
| open-console | The VM is active | none while `console_after_start` holds, else the question of section 5.6 |
| force-off | **Any active state** (running, paused, suspended, stopping, other active) (SAF-16) | "Force off ends the VM at once, like pulling the power cable..." |
| finalize | The current stage is `finalize` and the VM is inactive. While active: "Shut down Windows first (Start > Power > Shut down)." | Finalise confirmation |
| restore-display | Not read-only, the VM is inactive, and it has exactly one video device whose model is `none` (SAF-17). The model given back is `record.setup_video`, or `vga` when that is absent, and the confirmation names it. | Restore confirmation |
| reset-record | `record_state` is `none`, `invalid` or `mismatch` | Reset confirmation |
| start-over | `record_state == "ok"`, the record is not adopted, the VM is inactive, the record has no step entry other than `start-install`, `boot-from-dvd` and `storage-driver`, and finalize is not derived done (SAF-07, O-W19). So there is no `windows-installed`, no later answer, no `finalize`, no `restore-display` and no id this version does not know. The steps of earlier stages stay enabled, so `windows-installed` can be unticked after later steps were answered; those answers still show that Windows was installed. An adopted record (Set Up This VM, Reset Setup Record) cannot show that Windows is not installed, so Start Over is never offered for it, also after its next Start wrote `start-install`. Otherwise the action is hidden and its tooltip reads: "Windows is installed in this VM. To delete it, use Delete in the virt-manager main window, which asks about each disk." | Start-over confirmation with an opt-in volume checkbox |

**Overall result (SAF-19).**

- **When every stage is complete and every report is `on` and every test is
  `pass`:** "Setup finished. Everything you checked was reported working."
- **When every stage is complete but some are not:** `ngettext("All steps are
  answered, but %(count)d item is not confirmed as working:", "All steps are
  answered, but %(count)d items are not confirmed as working:", count)`,
  followed by the list. The list holds every report that is not `on` and every
  test that is `fail` or `skip`; a skipped test reads "not tested". Nobody has
  said of an unknown report or a skipped test that it does not work (gui-14).
- **Otherwise:** "Current stage: %(stage)s."

Every result text adds: "blueVM did not check anything inside Windows; these
are your answers."

**Banner (SAF-03).** `banner` is set when `readiness` is given,
`start_paths_unguarded(guest, results)` is true, and `readiness` has a
`start-gpu-driver` ERROR:

> "Do not start this VM with virt-manager's Run button, virsh or autostart:
> they skip blueVM's checks. The host driver %(driver)s still uses the GPU,
> and a start now can freeze the desktop. Use the Start button on this page."

**Display hint (SAF-18).** In Looking Glass mode, while the VM runs and
`live_guest` is given, the hint reads "Looking Glass client: SPICE at
%(address)s, port %(port)s". The values come from the live `<graphics
type='spice'>` element. When the VM runs without an emulated display, as after
the finalisation, the hint adds: 'The console window has no picture now and only
says "%(text)s". Windows shows in the Looking Glass client.' The quoted text is
what upstream's console shows then, in the language of the user: "Connecting to
graphical console for guest" (gui-13).

**Console (gui-13).** `console_after_start` is `has_emulated_display()` of the
XML that the VM runs with, or of the stored one while it is off: one of its video
devices has another model than `none`. In Looking Glass mode that ends with the
finalisation. A direct build keeps its display (W-D17). Without a display the
console does not open after a start, and Open Console asks first (section 5.5).
The name is the one that Phase 5 uses (its section 5.3), and slices L2a and L5 go
on from here.

**Error of a start (gui-19).** A VM that runs was started since the last start
that failed, for example in the main window. `last_error` is None then for the
action `start`, and the next write drops it from the record (section 4.4).
Reading the page writes nothing, because a write beside an answer of the user
could lose that answer (section 4.4). So the error is back after a stop when
nothing was stored while the VM ran. Its text is therefore about this page only:
"The last try on this page failed: %(action)s, %(time)s.", which stays true.

**Folder permissions (SAF-14).** `access_fix_text` has one line per
`AccessFix`, with both undo commands (section 3.6).

### 4.7 Readiness and the start gate

```python
class GateItem:  check_id, status, title, detail, advice, action    # action = getattr(result, "action", None)
class StartGate:
    items: list[GateItem]
    needs_ack: bool                 # remote: the user confirms what blueVM cannot see
    access_problems: list[AccessProblem]   # behind the start-access items, for fix_access()
    blocking -> list[GateItem]      # STATUS_ERROR
    warnings -> list[GateItem]      # STATUS_WARNING
    unknown -> list[GateItem]       # STATUS_INFO
    can_start -> bool               # not blocking
    signature() -> tuple            # sorted (check_id, status) of every non-OK item but start-memory,
                                    # plus needs_ack

class HugepageStatus: page_kib: int; available_pages: int; source: str     # "sysfs" | "freepages"

def meminfo_value_kib(text, key) -> int | None
def boot_vga_state(hfs, address) -> bool | None
def relevant_results(results, vm_addresses) -> list[CheckResult]
def hugepage_status(conn, hostfs=None) -> HugepageStatus | None
def readiness_items(conn, guest, results, hostfs=None) -> list[GateItem]
def start_paths_unguarded(guest, results) -> bool
def evaluate_start_gate(conn, dom, guest, record, results, hostfs=None, checker=None) -> StartGate
```

**Order rule (T-10).** Each function that may read host files first asks
`conn.is_remote()`. On remote connections it applies the remote rule and
never calls `local_hostfs`. Otherwise it uses `hfs = local_hostfs(conn,
hostfs)`.

**`readiness_items(conn, guest, results, hostfs)`** works without a domain,
so `build_preview` uses it before Create and the start gate uses it before
every start (W-D19). It produces these items:

| Id | Rule |
|---|---|
| `start-connection` | ERROR unless the connection is privileged QEMU (section 3.7) |
| `start-network:<name>` | One item per `<interface type='network'>` source of the guest (SAF-24). ERROR when the network is missing or inactive: libvirt refuses to start the VM. The advice says how to start it in Connection Details > Virtual Networks. |
| `start-boot-vga:<addr>` | Local with `hfs`: ERROR when `boot_vga_state(hfs, addr) is True` ("The firmware uses %(address)s as its boot display. It must stay with the host. Make the integrated GPU the primary display in the firmware setup."). |
| `start-gpu-driver:<addr>` and `start-hostdev:<addr>` | One item per PCI hostdev function, classified below (SAF-02) |
| `start-hostdev-remote` | Remote, when the guest has any PCI hostdev: INFO "blueVM cannot see the drivers, boot display and disks of the remote host." The gate then sets `needs_ack`. |
| `start-disk:<target>` | ERROR for a `disk` or `lun` device without `<readonly/>` whose type is not `file` or whose source is a host device (`diskusers.is_host_device()`: under `/dev`, also as `//dev/sda` or `/dev//sda`; on a local connection also a link to a device and a device node elsewhere), and for any hostdev of type `scsi`, `scsi_host` or mode `capabilities` type `storage`. The same rule as section 3.5: "The VM's disk %(target)s is the host device %(path)s. blueVM does not start a VM that writes to a disk or partition of this computer, because that can destroy Fedora, a native Windows installation or the shared EFI system partition. Remove the disk in the VM details." Phase 4's shared host-storage guard (SEC-04 item 5) replaces this item once it exists. |
| `start-usb:<vendor>:<product>` | WARNING for each USB hostdev: "blueVM does not check USB devices yet. Make sure the host keeps its own keyboard and mouse." |
| `start-hugepages` | See the huge page rules below |

**PCI function classification (SAF-02).** This runs for each PCI hostdev
function `a`, on a local connection with `hfs`:

- `cls = sysfs_class_lookup(hfs)(a)`.
- `drv = sysfs_driver_lookup(hfs)(a)`.
- `managed` is the hostdev's `managed` attribute, which is true unless it is
  explicitly `no`.
- `display = cls is not None and cls >> 16 == 0x03`.
- `audio = cls is not None and cls >> 8 == 0x0403`.
- The **GPU slots** are the slots (`slot_key`) of the hostdev functions that
  are display-class. Deriving them from the VM's own functions needs no record
  field and also works for adopted records.
- **Title (gui-9).** An item is titled "PCI device %(address)s". One with the
  hand-off text is about the whole card: its title is the name on the box and
  the slot, "NVIDIA GeForce RTX 3070 Ti (0000:01:00)". libvirt calls the same
  card "GA104 [GeForce RTX 3070 Ti]"; without a name the title has the vendor
  and device ids. The Setup tab shows the functions of a card as one entry
  (section 5.8).

| Situation | Status and id | Text |
|---|---|---|
| `drv is None` (no sysfs entry) | ERROR `start-hostdev:<a>` | "The PCI device %(address)s does not exist on this host." |
| `drv == "vfio-pci"` | OK `start-hostdev:<a>` | |
| `drv` is `""` or `pci-stub`, managed | OK | libvirt binds it to vfio-pci; no host driver is unbound |
| `drv` is `""` or `pci-stub`, `managed='no'` | ERROR `start-hostdev:<a>` | In a GPU slot "libvirt does not bind %(address)s to vfio-pci for this VM." plus the hand-off text; elsewhere the text goes on "Bind it to vfio-pci first." [S] libvirt refuses an unmanaged device that is not on vfio-pci or another known stub (virhostdev.c). |
| Host driver, `managed='no'` | ERROR `start-gpu-driver:<a>` (display) or `start-hostdev:<a>` | "The host driver %(driver)s uses %(address)s, and libvirt does not take it for this VM." plus the hand-off text |
| Host driver, managed, display | ERROR `start-gpu-driver:<a>` | "The host driver %(driver)s uses the GPU function %(address)s. libvirt would unbind it when the VM starts, and doing that while the desktop runs can freeze the host." plus the hand-off text (Phase 4 D-01, facts F3.3) |
| Host driver, managed, audio, in a GPU slot | WARNING `start-hostdev:<a>` | "libvirt takes %(address)s (%(driver)s) from the host when the VM starts and gives it back when the VM stops. It is the HDMI audio of the GPU; the host does not need it." |
| Host driver, any other case (for example amdgpu on the iGPU, nvme, xhci_hcd, a NIC, or audio outside a GPU slot) | ERROR `start-hostdev:<a>` | "The host driver %(driver)s uses %(address)s (%(class)s). It may hold this computer's display, disk, keyboard or network, so blueVM does not give it to the VM. Remove it in the VM details." |
| Local without `hfs` (test connection without an override) | INFO `start-hostdev:<a>` | "blueVM cannot read the host's PCI devices here." The start question puts "Not checked: " and the title before it. |

`boot_vga` is checked for every function, independently of the table.

**A card that no VM can have yet** (S7N-01 in FASE4-BLUEVM-HOST.md). When a
function in a GPU slot is a USB controller that is not on vfio-pci
(`detect.is_host_usb()`), also one that the VM leaves out, no step for one
function helps: nothing binds the controller at boot, and without it the IOMMU
group of the card cannot be used. The ids and statuses of that slot stay those
of the table. The texts lose their last sentence ("Bind it to vfio-pci first.",
"Bind it to vfio-pci at boot first.", "Remove it in the VM details."), and the
advice of each ERROR is the hand-off text of section 3.9 for such a card, which
says how to take out all of it. The same goes for `start-boot-vga`, whose last
sentence names the firmware setup, because no setting there helps such a card
(U-1). The results of the Host Check do not change that.

**Huge page rules for `start-hugepages`:**

- **Sources.**
  - On a local connection with `hfs`: `Hugepagesize` from `/proc/meminfo`,
    and `free_hugepages` minus `resv_hugepages` from
    `/sys/kernel/mm/hugepages/hugepages-<size>kB/` (source "sysfs").
  - Otherwise `ncells = conn.getInfo()[4]`, then
    `conn.getFreePages([2048], 0, ncells)` summed over the cells, with the
    2 MiB page size assumption stated (source "freepages"). [V] The fixture
    has one cell, and the test driver reports 7 pages for cell 0 (T-12).
- **Status.**
  - available × page size >= the VM memory gives OK;
  - no data gives INFO;
  - less, when Host Check has a result `hook` with STATUS_OK (Phase 4's
    installed hook), gives INFO: "The host has %(free)s free in huge pages;
    the VM needs %(need)s. The blueVM hook reserves them when the VM starts."
    (SAF-09);
  - less, on a remote connection, gives WARNING: "The host has %(free)s free in
    huge pages; the VM needs %(need)s. The start fails unless the pages are
    reserved first, for example with 'sudo bluevm-host hugepages alloc --gib
    %(gib)d' on the host; the guide explains the step." `gib` is the VM memory
    rounded up to whole GiB, the unit of that command;
  - less, on this computer, when the result `hook` says that the hook is not
    there, gives ERROR: "... The blueVM hook reserves them when the VM starts,
    but it is not installed.", with the advice "Run 'sudo bluevm-host
    install-hooks' once in a terminal.";
  - less, otherwise, gives WARNING: "... The blueVM hook reserves them when the
    VM starts. If it is not installed yet, run 'sudo bluevm-host install-hooks'
    once." (gui-4). Only root can see the hook, so this is what the user reads
    as long as the results of the check as root stay on the Host Check page.
- **Later step: the result of the check as root (check-2).** The Setup tab, its
  check before the start and `start_vm()` use the results of `run_host_checks()`,
  and none of these has the id `hook`. So on this computer the user always reads
  the last text, which is true with and without the hook. Only tests reach the two
  rules above it. What is missing belongs to `window.py` and `hostcheck.py`
  (Phase 4, slice S10): the window keeps the `hook` result of the last check as
  root, gives it to the Setup tab, and forgets it when `bluevm-host` changed
  something. `_load()`, `_check_start()` and `start_vm()` then all add it to their
  results, because `start_vm()` compares its gate with the one that the user
  confirmed. `start_paths_unguarded()` below gets it that way too.

**Memory rule for `start-memory` (gui-4).** On this computer the start check says
beforehand what the hook would say, with the rule and the numbers of the hook
itself: `qemuhook.capacity()`, `overhead_kib()` and `read_meminfo()` (Phase 4
section 7.6). A test compares the two for the same numbers. There is no item when
the VM uses no huge pages, when the pages are free already, or when blueVM cannot
read one of the numbers.
- The hook's `host-too-small` gives ERROR: "The VM needs %(need)s of memory, and
  QEMU about %(overhead)s more. This computer has %(total)s and must keep
  %(floor)s for itself, so the VM cannot start.", with the advice "In the VM
  details under Memory, lower Current allocation and then Maximum allocation to
  %(mib)d MiB (%(gib)d GiB) or less." The order matters: virt-manager keeps the
  maximum from going below the current allocation.
- The hook's `low-memory` gives WARNING: "The start needs %(need)s of free memory,
  and only %(free)s is free now.", with the advice "Close applications, for
  example the web browser, or restart the computer. Otherwise the start fails."
  Other programs change this number all the time, so `signature()` leaves the
  item out: it never asks the user a second time.

**`start_paths_unguarded(guest, results)`** is true when any PCI hostdev is
managed and no Host Check result with id `hook` has STATUS_OK. In either
other case every start path is safe:
- with `managed='no'` (O-W17), libvirt refuses the start while a host driver
  holds the device ([S] virhostdev.c);
- Phase 4's hook guard refuses `gpu-in-use-by-host` for every start path of a
  blueVM VM (phase4 spec §7.7).

**`evaluate_start_gate(conn, dom, guest, record, results, hostfs)`** builds the
gate from these items:

- `readiness_items(conn, guest, results, hostfs)`, with the short hand-off text
  of section 3.9.
- `start-card-user:<addr>`: ERROR for each other active VM that has a PCI
  function of this VM, once for all functions of a card: "The VM %(name)s uses
  this card and runs now. Shut it down first." (gui-18). Without it the hook
  refuses the start first, and its reason is the memory that the other VM has.
  What each VM runs with comes from libvirt, so this works on a remote
  connection too.
- `start-memory`: the memory rule above.
- `start-vm-state`: ERROR unless the VM is inactive.
- `start-media`: for each recorded install medium whose drive is still
  attached with that source:
  - OK when `storageVolLookupByPath(source)` finds a volume;
  - otherwise, on a remote connection, ERROR (only pool volumes work
    there);
  - otherwise, on a local connection with `hfs`, OK when the file is there, and
    ERROR when it is gone ("The Windows ISO %(path)s is gone...");
  - otherwise INFO, when a folder on the way to the file keeps the user out:
    "blueVM may not look into the folder of %(path)s, so it cannot tell whether the
    file is there.";
  - otherwise, on a local test connection without `hfs`, INFO.
- `start-access:<target>` (gui-10): ERROR on a local connection for each disk and
  DVD drive in a folder that QEMU may not search (section 3.6), unless the file is
  gone: "QEMU runs as user %(user)s and cannot open %(path)s, because it may not
  search these folders: %(dirs)s.", with the advice "Click Fix Permissions to let
  QEMU search these folders." The gate keeps the `AccessProblem` objects for that
  button. This item is not in `readiness_items()`: the summary of the wizard has a
  section of its own.

  A folder can keep the user out as well, such as one of root with mode 0700. Then
  blueVM cannot see whether the file is there, and upstream's check calls every
  folder below closed too, also after QEMU got access to it. So the item is there
  only when blueVM can look at one of the closed folders itself. It names them all,
  so that one command opens them, and it goes when QEMU may search the outer one.
- **Host Check.** `relevant_results(results, hostdev addresses)` mapped to
  items:
  - ERROR blocks;
  - WARNING is listed in the confirmation;
  - INFO is listed as "not checked";
  - an unknown status string is treated as WARNING.
- `needs_ack` = remote and the guest has any PCI hostdev.

**`relevant_results`** keeps these results:
- every result whose id has no `:`;
- a result whose id suffix after the first `:` parses as a PCI address
  (`PCIAddress.from_string`), only when that address is one of the VM's
  hostdev addresses. Today that is `gpu-iommu:<addr>`, and Phase 4's
  `gpu-binding:<addr>` flows in with no wizard change;
- every other `:` id, so that unknown ids from Phase 4 are shown.

Neither the gate nor readiness writes anything or stores its result.

### 4.8 Lifecycle actions

```python
class ActionError(Exception): message: str; details: str
class GateChanged(ActionError): gate: StartGate                  # SAF-10

class StartResult:     record: ProvisioningRecord | None; notices: list[str]; reset_nvram: bool
class DiscardResult:   undefined: bool; undefine_level: str | None     # "full" | "reduced" | "plain"
                       may_remain: list[str]; volume_deleted: bool; notices: list[str]
                       access_fix_text: list[str]     # the undo commands of the record (gui-11)

def hook_reason(text) -> str | None             # what the hook of blueVM says in an error of libvirt
def start_vm(conn, dom, record, shown_gate, *, acknowledged=False, hostfs=None, checker=None,
             now=None) -> StartResult
def force_off(conn, dom, record) -> None
def apply_finalization(conn, dom, record, *, now=None) -> FinalizationResult
def restore_setup_display(conn, dom, record, *, now=None) -> RestoreResult
def discard_vm(conn, dom, record, *, delete_volume=False) -> DiscardResult
def reset_record(conn, dom, now=None) -> ProvisioningRecord
```

Every `raise ActionError(...)` inside an `except` block uses `from e` (T-18).

**`start_vm`** runs these steps:

0. **Acknowledgement first (T-10).** When `shown_gate.needs_ack and not
   acknowledged`, raise `ActionError` ("The start needs your confirmation
   that the remote host keeps its display, disks and input.") before any
   libvirt call.
1. **Marker.** `checked = require_bluevm_domain(conn, dom, record.uuid)`. Refuse
   when `dom.isActive()`. This runs before any other call, so a refused start
   makes no libvirt call (T-07).
2. **Fresh gate (SAF-10).**
   `results = hostcheck.run_host_checks(conn, hostfs=hostfs)`, then
   `gate = evaluate_start_gate(conn, dom, checked.guest, record, results,
   hostfs=hostfs)`.
3. **Gate decisions.**
   - With `gate.blocking`, raise `ActionError` listing the items, and at the end
     "The Setup tab lists what keeps the VM from starting, and how to fix it."
   - When `gate.signature() != shown_gate.signature()`, raise
     `GateChanged(gate)`. GTK then checks the VM and the host again and asks
     a second time (section 5.8).
   - With `gate.needs_ack and not acknowledged`, raise `ActionError` ("The
     start needs your confirmation that the remote host keeps its display,
     disks and input.") (T-10).
4. **Start (SAF-15).**
   - **First start** (the record is not adopted and has no step entries): call
     `dom.createWithFlags(VIR_DOMAIN_START_RESET_NVRAM)`. libvirt then copies
     a fresh firmware variable store from the template, so a store left by an
     older VM of the same name is not reused ([D] libvirt API; [U] on the
     reference host). If that call fails with `VIR_ERR_INVALID_ARG` or
     `VIR_ERR_NO_SUPPORT`, call `dom.create()` instead and add the notice
     "This libvirt cannot reset the firmware variables. If an older VM of
     the same name left them, this VM uses them." ([V] The test driver fails
     with code 8.)
   - **Any other start:** `dom.create()`.
   - Documented edge (T-14): "first start" is read from the record alone.
     The next Start in blueVM resets the firmware variables again in two
     cases: when the record write after the first start failed and no step
     has been ticked since, and when the VM was first started outside blueVM
     (virt-manager's Run button, virsh or autostart; SAF-03) before any step
     was ticked. That drops the Windows boot entry among other variables;
     Windows Setup, or an installed Windows, is then expected to boot
     through the fallback boot path [U] (hardware item, section 9).
5. **Failure.** On `libvirtError`:
   1. Write `record.with_error("start", text)` with `update_record`. When the
      hook of blueVM refused the start, `text` is only what the hook says
      (`hook_reason()`, gui-3): the part of the error after "blueVM hook: ", up
      to the end of that line. libvirt puts the whole command of the hook before
      it, and can add lines after it.
   2. If that write also fails, the message still carries the start error,
      and the details add "blueVM could not save the error in its record:
      %(error)s" (T-14 b).
   3. Raise `ActionError(_("The VM did not start."), <the whole libvirt text>)`.
      The details go on with "The Host Check page shows what the host still
      needs." only when that is true: the hook did not refuse the start, because
      it says itself what to do, and a result of this start's Host Check is
      neither OK nor information (gui-5).

   An exact error-to-advice mapping needs messages captured on the reference
   host [U]; it is a later refinement.
6. **Success.** Write the `start-install` step if it is missing and clear
   `last_error`. If that write fails, return `StartResult(notices=["The VM
   runs, but blueVM could not update its checklist: %(error)s"])`. The start
   is not reported as failed (T-14 a).

GTK then calls `conn.schedule_priority_tick(pollvm=True, stats_update=True)`
and opens the console when the VM has an emulated display (section 5.5). [S]
While libvirt sends domain events, the VM's new state comes with them. Without
events the connection polls every few seconds, and the console window waits for
it. `pollvm` alone would only find new and removed VMs: `vmmDomain.tick()` reads
the state of a VM that the connection knows only together with the statistics.

**`force_off`** calls `require_bluevm_domain(conn, dom, record.uuid if record
else None)`. It refuses when the VM is not active, and otherwise calls
`dom.destroy()`. It is allowed in every active state (SAF-16).

**`discard_vm`** runs these steps (SAF-06, SAF-07, T-04, T-15):

1. `checked = require_bluevm_domain(conn, dom, record.uuid if record else
   None)`.
2. Refuse when the VM is active.
3. **Start-over rule.** When `record` is given, refuse unless the rule of
   section 4.6 holds for it ("Windows is installed in this VM, or its setup
   was finalized. To delete it, use Delete in the virt-manager main window,
   which asks about each disk.").

   Then read the record stored in the VM. Before any undefine, refuse unless
   the stored record is valid, names this VM and passes the rule too. The
   record the caller shows can be older than the stored one, for example
   when another window or client ticked `windows-installed` since.

   Without `record` (the Create rollback of section 3.10), refuse unless the
   VM has no stored record, as before Create wrote it, or a valid record of
   this VM that passes the rule, as the new record that Create writes does.

   The refusal reads "The setup record stored in this VM does not allow
   Start Over: Windows may be installed in it. Nothing was deleted. To delete
   the VM, use Delete in the virt-manager main window, which asks about each
   disk." A libvirt error while reading the stored record, other than missing
   metadata, propagates before any undefine.
4. From `checked.guest`, keep the name, the UUID, the NVRAM path
   (`guest.os.nvram`) and the source paths of the disks.
5. **Undefine ladder (T-04).** Flags are read with `getattr(libvirt, name, 0)`.
   1. **full:** `MANAGED_SAVE | SNAPSHOTS_METADATA | CHECKPOINTS_METADATA |
      TPM`, plus `NVRAM` when the XML has an NVRAM path.
   2. **reduced:** `MANAGED_SAVE | SNAPSHOTS_METADATA`, plus `NVRAM` when the
      XML has an NVRAM path. [S] The QEMU driver refuses an undefine while the
      NVRAM file exists unless `NVRAM` or `KEEP_NVRAM` is passed, so this step
      keeps the NVRAM flag.
   3. **plain:** `undefine()`.

   `undefine_level` records the step that worked. `may_remain` names the TPM
   state after the reduced or plain step, and the NVRAM path after the plain
   step.

   [V] On the test driver, the full step fails with code 8, because
   `CHECKPOINTS_METADATA` (0x10) and `TPM` (0x20) are unsupported (v1 gave
   the wrong reason). Without an NVRAM path the reduced step works. With an
   explicit `<nvram>` the reduced step also fails (`NVRAM` 0x4 is
   unsupported), and the plain step works.

   When every step fails, return `undefined=False`. Then nothing else
   happens and no volume is deleted, and the notice is "The VM '%(name)s' is
   still defined."
6. **Gone check.** `conn.lookupByUUIDString(uuid)` must fail with
   `VIR_ERR_NO_DOMAIN` ([V] code 42). If it succeeds, the VM was started
   meanwhile and is now transient ([V] safety_probe). The notice is then "The
   VM '%(name)s' was started while blueVM deleted it. It runs until it
   stops; its disk was kept." No volume is deleted.

   Else the first notice is "The VM '%(name)s' was deleted." The Setup tab can
   show another VM at once, so the notice has the name (gui-12).
7. **Volume.** This step runs only with `delete_volume` and
   `record.created_volume`. Delete with `vol.delete(0)` only when **all** of
   these hold:
   - the disk sources read in step 4 include `created_volume.path`, under any
     of its names (`diskusers.same_file()`; T-15; read from the parsed guest,
     not from the search below);
   - `conn.lookupByName(name)` fails with `VIR_ERR_NO_DOMAIN`, before the
     search and again after it. Another program can define a VM of that name in
     between, and the next check would take it for the discarded VM;
   - `disk_users(conn, path, fresh=True)`, the search of the media page with
     the lists that libvirt has at that moment (section 3.4), finds no other VM
     (SAF-06): neither one with the same text of the path, nor one with extra
     slashes, a link, the pool and the volume, or an argument for QEMU. The
     discarded VM's own name is removed, because virt-manager's list may still
     hold it for a moment. Only the exact name is: `win11-nvidia-2` counts;
   - the same search finds no image that is built on the volume
     (`is_backing_file`);
   - the search had every answer. A libvirtError in any of its calls, also in
     one that lists the VMs, pools or volumes, keeps the volume. So does any
     other exception;
   - `vol = pool.storageVolLookupByName(created.name)` has
     `vol.key() == created.key` and `vol.path() == created.path`. The key alone
     is not enough: the checks above were made for the path, and in a record
     that another client edited the two can name different files.

   The checks run in this order, so the lookup of the volume is the last one
   before the delete. Otherwise the volume is kept, with a notice that names
   the reason. The new ones of slice W1b are "blueVM kept the volume %(path)s:
   it is the backing file of another disk image." and "blueVM kept the volume
   %(path)s: it could not check whether another VM uses it. If none does, you
   can delete the volume in Connection Details > Storage. The error was:
   %(error)s". The second one says how to go on, because Start Over cannot be
   repeated: the VM is gone. For the same reason no exception leaves this step:
   it would hide that the disk is still there. A failing delete gives a notice.

   The search has the first three limits of section 3.5. It also misses a VM, or
   an image built on the volume, that another program makes after the search has
   read the VMs or that pool: no check can close this last moment.
8. User-chosen storage is never deleted.
9. **What stays (gui-11, gui-12).** Each disk image of the VM that was not
   deleted, and that no notice of step 7 names, has its own notice: "The disk
   %(path)s was kept. To use it again, click New Windows VM and choose 'Use an
   existing disk image file'." The last words are the option of the media page.
   `access_fix_text` has the undo commands of the record (section 3.6): the
   folders stay open for QEMU, and the record that has the commands is gone with
   the VM. Without a record there is neither this nor "was deleted": the rollback
   of Create says itself what is left.

**`reset_record`** runs these steps:
1. `checked = require_bluevm_domain(conn, dom)`, with no expected UUID,
   because the record is the thing being replaced.
2. Refuse when the current record is valid with a matching UUID, or too new.
3. `write_record(conn, dom, adopt_record(checked.guest, now))`.

### 4.9 Finalisation

```python
CHANGE_REMOVE_CDROM = "remove-cdrom"; CHANGE_VIDEO_NONE = "video-none"

class DeviceChange:  kind: str; device: Device; text: str        # translated
class FinalizationPlan:
    changes: list[DeviceChange]
    notices: list[str]          # things blueVM leaves alone, with the reason
    is_empty -> bool            # not changes
class FinalizationResult: changed: bool; notices: list[str]
class RestoreResult:      model: str; notices: list[str]

def plan_finalization(guest, record) -> FinalizationPlan          # pure, no mutation
def apply_plan(guest, plan) -> None                               # pure, mutates the parsed guest
def describe_finalization(plan) -> list[str]
def device_keys(guest) -> collections.Counter
def final_options(options) -> ProfileOptions                      # no ISOs; setup_display only in direct mode
```

**Planner rules.**

1. **Install cdroms.** For each recorded `InstallMedia`, find the cdrom disks
   with the same `bus` and `target`.
   - If there is none, the drive is already gone and nothing is planned.
   - If the drive's source equals the recorded `source`, or is empty
     (ejected), plan `CHANGE_REMOVE_CDROM`. The texts are "Remove the Windows
     installation DVD drive (sda, Win11_24H2_x64.iso)." and "Remove the
     virtio-win driver DVD drive (sdb, virtio-win.iso)."
   - Otherwise the drive holds other media. It is kept, with the notice
     "The DVD drive %(target)s now holds %(path)s, not the ISO blueVM
     attached. blueVM leaves it in place."
   - A cdrom the user added (another target) is never touched.
2. **Setup video, Looking Glass mode only.**
   - Plan `CHANGE_VIDEO_NONE` when `display_mode(guest) == DISPLAY_LG`,
     `record.setup_video` is set, the guest has exactly one video device, and
     its model equals it. The text is "Switch off the emulated VGA display
     used during installation. The picture then comes only from the NVIDIA
     GPU through Looking Glass."
   - If the model is already `none`, nothing is planned.
   - Any other model, or more than one video device, gets a notice and stays
     as it is.
3. **Direct mode (W-D17, SAF-04).** The video is never changed. The notice
   reads: "In monitor mode the emulated display stays. The console window is
   the only keyboard and mouse path until blueVM can pass USB devices
   through. Windows shows two displays; set the NVIDIA monitor as the main
   display in Settings > System > Display." [U] (section 9). A test asserts
   that no direct-mode plan ever contains `CHANGE_VIDEO_NONE`.
4. **Nothing else.**
   - No boot-order edit. The disk keeps `<boot order='1'/>`, which is
     equivalent to the final build's default boot, and a removed cdrom takes
     its own boot entry with it.
   - Finalisation never touches `<os>`, `<features>`, `<cpu>`,
     `<memoryBacking>`, `<cputune>`, `<metadata>`, hostdevs or SPICE.
   - It never calls `set_defaults`.

**`apply_plan`.**
- A cdrom is removed with `guest.remove_device(disk)`.
- The video is changed by removing the old video device and adding a fresh
  `DeviceVideo` with `model = "none"` and no address. The element stays,
  because [S] libvirt and virtinst add a default video when graphics exist
  without one. A fresh device carries no stale PCI address, and it equals
  the profile's final build.
- SPICE graphics are never removed: [S] `remove_device` would also remove the
  SPICE audio and leave the ich9 sound card's audio reference dangling.

**`final_options(options)`** copies the install options with
`install_iso=None`, `virtio_win_iso=None`, and `setup_display=True` only in
direct mode. It is used by the invariant test (section 6.4).

**`apply_finalization`**, in order (SAF-12, T-05, T-06, T-14):

1. `checked = require_bluevm_domain(conn, dom, record.uuid, secure=True)`.
   Refuse when the VM is active: "Shut down Windows first. Changes made
   while the VM runs apply only at the next full stop and start."
2. `plan = plan_finalization(checked.guest, record)`. If it is empty, return
   `changed=False` without a define.
3. Keep `before_raw = checked.raw_xml`, libvirt's own SECURE text, in memory
   only. Call `apply_plan(checked.guest, plan)` on the same guest object the
   plan was made from (a `DeviceChange` holds that object's devices). Then
   compute `new_xml = checked.guest.get_xml()` and `expected =
   device_keys(checked.guest)`.
4. **Re-check.**
   - `again = require_bluevm_domain(conn, dom, record.uuid, secure=True)`. If
     `again.raw_xml != before_raw`, raise `ActionError("The VM changed while
     blueVM prepared the change. Try again.")` without a define ([V] two
     reads are equal when nothing changed).
   - Check `dom.isActive()` again immediately before the write, and refuse
     without a define if it is active (T-14 e).
5. **Define.** `conn.defineXML(new_xml)`. On `libvirtError`, raise
   `ActionError` with the libvirt text. There is no rollback define, because
   nothing changed (T-05 case 7).
6. **Post-check.** Read again with
   `after = require_bluevm_domain(conn, dom, record.uuid)` and require all of:
   - the marker is valid (the call checks it) and the UUID is unchanged;
   - `device_keys(after.guest) == expected`;
   - `plan_finalization(after.guest, record).is_empty`;
   - `read_record(conn, dom)` is not None and has the same `uuid`.

   Any exception raised while it reads back is a failed condition too, not
   only NotBlueVMError and RecordError (for example a libvirtError from
   `XMLDesc` or `metadata`), with the details "blueVM could not check the
   stored VM: %(error)s".

   On any failure, call `conn.defineXML(before_raw)` and raise `ActionError`
   naming the failed condition. If that rollback define fails too, the
   `ActionError` says so and names the manual path: "Check the devices with
   'virsh -c %(uri)s edit %(vm)s'.", with the URI of the connection, because
   virsh of a user without `-c` usually connects to `qemu:///session`, and with
   the VM as in the Start confirmation (section 5.6). No second exception escapes
   (T-05 case 6).
7. **Record.** `update_record(..., with_step("finalize", "done"))`. If that
   write fails, return `FinalizationResult(changed=True, notices=[...])` with
   no rollback, because finalize is derived from the XML (T-14 c).

**`restore_setup_display`** follows the same pattern: shut off, SECURE read
keeping the raw text, re-read and compare, one define, post-check, and
rollback to the raw text.
- It requires exactly one video device with model `none`.
- When the record names no setup display (an adopted record of a final XML,
  or a record that lost it), it first stores `setup_video = "vga"` with
  `update_record`. Then it repeats the SECURE read and the checks, so that
  the re-read before the define compares with the stored text. When that
  write fails, it raises `ActionError("blueVM could not update the setup
  record. Nothing was changed.", details)` and changes nothing, because a
  restored display that the record does not name would never be planned off
  again.
- It replaces the video device with a fresh
  `DeviceVideo(model=record.setup_video or "vga")` (SAF-17).
- Its record update records `restore-display`, removes the `finalize` entry
  and keeps `setup_video` as `current.setup_video or model`, for a stored
  record that lost it after the caller read it.

Any exception raised while the post-check reads back is a failed condition
with the details "blueVM could not check the stored VM: %(error)s", followed
by the rollback. If the define fails after the setup display was stored, the
stored `setup_video` is harmless: the video stays `none`, nothing is planned,
and Restore stays offered. Finalize completion is derived from the XML, so
the finalize stage becomes current again once the stages before it are
answered (an adopted record starts without answers), and finalising again
switches the display off. The ISOs are not re-attached; the user can add
media in the VM details.

**`device_keys(guest)`** is a multiset of device identities. Controllers,
addresses, aliases and boot orders are ignored, because libvirt adds or
changes them on define.

| Device | Identity |
|---|---|
| disk | (device, bus, target, source path) |
| hostdev | (type, PCI address, managed) |
| interface | (type, source, model, MAC) |
| video | (model) |
| graphics | (type) |
| sound | (model) |
| audio | (type, id) |
| input | (type, bus) |
| shmem | (name, model, size) |
| tpm | (model, backend type, version) |
| channel | (type, target name) |
| memballoon | (model) |
| redirdev | (bus, type) |
| console and serial | (type) |
| other | (tag, model or type) |

**`describe_finalization`** returns the plan texts followed by the notices.
The summary page adds two more lists:
- `install_only_text`: what exists only during installation;
- `kept_text`: one phrase per kept device kind, for example "the NVIDIA GPU
  (2 functions), TPM 2.0, configured for UEFI with Secure Boot (SAF-21), the
  virtio disk and network card, SPICE input and clipboard, the Looking Glass
  shared memory and its sound card, the USB 3 controller". In direct mode it
  adds "the emulated display, as the console's keyboard and mouse path".

### 4.10 Adopt, reset and listing

```python
class SetupVM:   name, uuid, marker_version, record_state, stage, read_only_reason
                 # record_state: "ok" | "none" | "invalid" | "too-new" | "mismatch"
def list_setup_vms(conn) -> list[SetupVM]
```

- **`list_setup_vms`** goes through `conn.listAllDomains(PERSISTENT)`, which
  is live libvirt, so runtime-defined domains are listed. For each domain it
  reads `XMLDesc(INACTIVE)`, parses the marker and the record with
  `record_from_domain_xml`, and reads the state.
  - VMs without a marker are not listed at all.
  - A newer marker version is listed read-only.
  - A record whose uuid differs from the domain is `mismatch`. The usual cause
    is a clone, because [S] Cloner copies `<metadata>`.
  - Every state (`ok`, `none`, `invalid`, `too-new`, `mismatch`, newer marker)
    has a test (T-20).
- **`reset_record`** (section 4.8) is offered for `none`, `invalid` and
  `mismatch`, always after a confirmation. For `none` the button reads "Set
  Up This VM".

### 4.11 Resume after a reboot

Nothing runs in the background, and nothing depends on in-memory listeners
(unlike upstream's createvm reboot watcher).

- **Host reboot or virt-manager restart.** The user opens blueVM > Continue
  Setup. `list_setup_vms` reads the records, and `evaluate` derives the stage
  from the record, the inactive XML and the domain state.
- **Guest reboots during Windows Setup.** The VM keeps running, with
  on_reboot left at its default (restart). The disk-first boot order lets
  Setup continue from the disk ([V] profile.py `_set_boot_order`).
- **Host readiness.** It is re-measured at every start, so a reboot that
  enabled IOMMU or vfio-pci binding shows up immediately.
- **Refresh.** The Setup tab refreshes on the selected `vmmDomain`'s
  "state-changed" signal. [S] That signal fires for lifecycle changes and for
  METADATA_CHANGE events, including writes by other clients.
- **A failure at any stage leaves a resumable state.** Section 6.4 tests a
  failure in each stage's action, then a fresh read that shows the same
  current stage with the action still offered (ROADMAP "gagal-resume setiap
  tahap").

### 4.12 Confirmations (texts built in pure code, shown by GTK)

```python
class Confirmation:  text: str; details: list[str]; checkbox: str | None; checkbox_required: bool
def start_confirmation(guest, host_keeps_text, gate) -> Confirmation
def finalize_confirmation(guest, plan) -> Confirmation
def restore_display_confirmation(guest, model) -> Confirmation
def force_off_confirmation(guest) -> Confirmation
def console_confirmation(guest) -> Confirmation                 # only without an emulated display
def reset_record_confirmation(guest, record_state) -> Confirmation
def start_over_confirmation(guest, record) -> Confirmation
# wizard.py:
def create_confirmation(preview) -> Confirmation
def access_fix_confirmation(problems, pools) -> Confirmation    # pools: HostFacts.pools
```

There is no `title` field. The dialog of section 5.6 has no title parameter, so
every confirmation uses the default title, and the text carries the question
(T-16). The contents are specified in section 5.6. Each confirmation names the
effect, the recovery and the rollback. In `start_confirmation()` the recovery
comes before the items of the gate, so that a long list never pushes it out of
sight, and each item has its advice. Tests assert the important phrases, their
order and the named placeholders.

---

## 5. GTK

### 5.1 Entry points

- **blueVM menu** (`virtManager/bluevm/menu.py`, W5):
  - "_Host Check..." opens `vmmBlueVM.show_instance(manager, conn,
    page="hostcheck")`;
  - "_New Windows VM..." opens `vmmBlueVMWizard.show_instance(manager, conn)`;
  - "Continue _Setup..." opens `vmmBlueVM.show_instance(manager, conn,
    page="setup")`.

  All three share `_selected_conn(manager, title)`. With nothing selected it
  takes the only connection there is, because virt-manager selects nothing when
  it starts (gui-1). With more than one it keeps the existing "No connection is
  selected." texts and hints, which `test_bluevm_ui_menu_host_check` pins. It
  also refuses an inactive connection, with the same pattern: "Double-click it in
  the main window to connect it, and enter the password within 30 seconds when a
  window asks for it. Then try again." After that time the connection fails with
  "Timeout was reached".

  "Continue Setup..." opens the VM that is selected in the main window when it is
  one of blueVM, else the one that the tab would show anyway (gui-21).
- **blueVM window** (W5): a second notebook page "_Setup" (`setup-align`)
  holds `vmmBlueVMSetup`.
  - `show_instance(parentobj, conn, page=None, vm_uuid=None)` switches the
    page and selects the VM, as soon as libvirt has it. `page=None` keeps the
    page that the window shows.
  - Both pages read the host when the window opens. While it is open, the
    Setup tab reads again each time it comes to the front, and Host Check runs
    again when it is asked for (`page="hostcheck"`).
- **No upstream changes.** createvm and manager.ui are untouched. The
  existing `# blueVM:` menu hook in manager.py is enough.

### 5.2 Import and call rules (T-01, T-16)

1. **Lazy imports.** No `virtManager/bluevm` module imports any of these at
   module level: `vmwindow`, `createvm`, `manager`, `host`, `systray`,
   `vmmenu`, `addhardware`, `details` (the package or any submodule) or
   `lib.graphwidgets`. They are imported inside the handler that needs them,
   as `window.py` already does for `vmmManager` and upstream does at
   `engine.py:412` and `vmmenu.py:322`. Example: `from ..vmwindow import
   vmmVMWindow` inside the console handler.
   - [V] Importing `virtManager.vmwindow` or `virtManager.createvm` without a
     display aborts the Python process with SIGABRT
     (`tests-probe-imports.out`). That would kill the whole pytest run.
   - `.pylintrc` already disables `import-outside-toplevel`.
   - The pure AST test in `tests/test_bluevm_gtkguard.py` enforces this rule.
2. **Module-attribute calls.** GTK modules call the functions of the worker
   registry (`WORKER_FUNCTIONS` in `tests/bluevm_gtkstub.py`) as module
   attributes, for example `wizard.create_vm(...)`,
   `provisioning.start_vm(...)` and `hostcheck.run_host_checks(...)`, so
   that a test's `monkeypatch` (`install_recorders()`) reaches every call.
   They never bind one by name:
   - no `from virtinst.bluevm.<module> import <name>`, also not with `as`,
     `*` or from the package `virtinst.bluevm`;
   - no copy kept in a global, a class attribute (also in a nested class, a
     property, a staticmethod or a classmethod), a dict key or value, a
     list, tuple, set or frozenset, a bound method, a `functools.partial` or
     `functools.wraps` wrapper, or a default argument.

   Other names of those modules, such as `status_text` and `summarize`, may
   be imported by name. Two checks enforce the rule:
   `test_bluevm_gtkguard_worker_imports`, which checks the registry against
   this design (3 modules, 21 names), and `check_workers()` with
   `kept_workers()`, which run before every `run_thread()` and `run_job()`
   of the stand-ins and fail while a loaded `virtManager.bluevm` module, the
   package included, keeps a real registry function. They do not look into
   closures or instance attributes.
3. **Text rendering (SAF-13).** Text from a record, from libvirt or from the
   user is shown with `set_text()`, or escaped with `xmlutil.xml_escape()`
   before any markup. The Host Check row helpers already escape their input.

### 5.3 Wizard window (`ui/bluevm-wizard.ui`, `virtManager/bluevm/wizard.py`)

`vmmBlueVMWizard(vmmGObjectUI)`:
- one instance per connection URI;
- `show_instance(parentobj, conn, on_created=None)`.

`on_created(uuid)` defaults to opening the blueVM window on the Setup tab
with that VM (W5 wires it). W4 tests inject a recorder.

**Widgets.** The ids below are also the ATK names, which are untranslated per
test_dist. All visible labels are `translatable="yes"`, and entries, spins
and check buttons have mnemonic labels.

| Id | Widget | Purpose |
|---|---|---|
| `vmm-bluevm-wizard` | GtkWindow | Title "New Windows VM - blueVM" (code sets "%(connection)s - New Windows VM - blueVM"), 760x640 |
| `wizard-header` | GtkLabel | "Step %(number)d of %(total)d: %(title)s" |
| `wizard-pages` | GtkNotebook | show-tabs False; pages `page-host`, `page-resources`, `page-media`, `page-gpu`, `page-summary` |
| `wizard-busy-box`, `wizard-spinner`, `wizard-busy` | GtkBox, GtkSpinner, GtkLabel | Worker in progress, the inline worker error (section 5.7), or that Forward stayed for a warning (section 5.4) |
| `wizard-cancel`, `wizard-back`, `wizard-forward`, `wizard-create` | GtkButton | "_Cancel", "_Back", "_Forward", "C_reate" (Create is visible only on the summary page) |
| `host-summary-icon`, `host-summary` | GtkImage, GtkLabel | `hostcheck.summarize(results)` |
| `host-list` | GtkListBox | Non-OK results. Rows reuse `virtManager.bluevm.hostcheck.result_markup`, `status_icon_name`, `accessible_name` and `accessible_description` (public helpers; not modified) |
| `host-conn-problem` | GtkLabel | `facts.conn_problem` |
| `host-open`, `host-recheck` | GtkButton | "Open _Host Check" (the blueVM window), "Check _Again" |
| `mem-default`, `mem-balanced`, `mem-custom` | GtkRadioButton | "_Default: 24 GiB for Windows", "Ba_lanced: 16 GiB for Windows" (Alt+B is Back), "C_ustom:" |
| `mem-custom-gib` | GtkSpinButton | Range: `WIN11_MIN_MEMORY_GIB` to `max_memory_gib()` (section 3.4) of the choices that the window had when it read the host; 256 when unknown |
| `mem-host-keeps`, `mem-warnings` | GtkLabel | Plan text and warnings, also that the size of the host memory is unknown |
| `cpu-strategy` | GtkComboBoxText | ids = strategies, "(recommended)" suffix |
| `cpu-cores` | GtkSpinButton | 1 to the candidate cores of the strategy (max = None) |
| `cpu-summary`, `cpu-warnings` | GtkLabel | CPUPlan text and warnings |
| `vm-name`, `vm-name-hint` | GtkEntry, GtkLabel | Default `suggest_vm_name()`. The hint: "Letters, digits, dots, hyphens and underscores." |
| `iso-windows`, `iso-windows-browse`, `iso-windows-pool` | GtkEntry, GtkButton, GtkButton | "Browse..." opens the file chooser, "From a Storage Pool..." the `vmmStorageBrowser` with REASON_ISO_MEDIA (section 5.4) |
| `iso-virtio`, `iso-virtio-browse`, `iso-virtio-pool` | GtkEntry, GtkButton, GtkButton | Same; pre-filled with `facts.virtio_win_hint` |
| `iso-warnings` | GtkLabel | What `check_page` warns about for the two ISO files (section 5.4) |
| `media-help` | GtkLabel | Where the ISOs come from (blueVM downloads nothing) |
| `disk-new`, `disk-existing` | GtkRadioButton | "Create a _new disk in a storage pool", "Use an _existing disk image file" |
| `disk-pool`, `disk-size`, `disk-pool-free` | GtkComboBoxText, GtkSpinButton, GtkLabel | Active qcow2-capable pools, default first; GiB (default `suggest_disk_gib`); "%(free)s free" |
| `disk-growth-ack` | GtkCheckButton | "I _understand that this disk can grow until it fills this computer's storage" (shown when the size exceeds the room; SAF-05) |
| `disk-warnings` | GtkLabel | What `check_page` warns about for the new disk: its growth (with the tick), its size and the default pool |
| `disk-path`, `disk-browse` | GtkEntry, GtkButton | REASON_IMAGE |
| `disk-erase-note` | GtkLabel | "Windows Setup can erase everything on this disk image." Also the other VMs that use it (SAF-08) |
| `disk-shared-ack` | GtkCheckButton | "_Use this disk anyway" (shown only when other VMs use it) |
| `gpu-list` | GtkListBox | One row per ready GPU (a radio button) with sub-labels per function, for example "0000:01:00.1 High Definition Audio Controller, host driver snd_hda_intel". A click on a row, or Space on it, chooses its GPU. The rows can take the focus: GtkListBox loses it on Tab when they cannot |
| `gpu-none` | GtkRadioButton | Never visible: in the group of the GPUs, active while none is chosen |
| `gpu-not-offered` | GtkLabel | Not-ready GPUs with reasons |
| `gpu-readiness` | GtkLabel | The chosen GPU's readiness and the hand-off text (section 3.9), and the note for each other VM that has it (section 3.4), or that none is chosen |
| `display-lg`, `display-direct` | GtkRadioButton | "Looking _Glass: Windows in a window on this desktop", "_Monitor on the NVIDIA card" |
| `lg-resolution` | GtkComboBoxText | `LG_RESOLUTIONS` with the shared-memory MiB |
| `display-lg-prereq` | GtkLabel | SAF-18: "Looking Glass needs: the Looking Glass client on this computer (blueVM does not install it); the same version of the Looking Glass host in Windows; a monitor or a dummy plug on the NVIDIA card; and write access for your user to the shared memory file, a host preparation step the guide describes. After setup, the console window stays black and Windows shows in the Looking Glass client." |
| `display-direct-note` | GtkLabel | SAF-04: "Windows shows on the monitor connected to the NVIDIA card. blueVM cannot pass USB devices through yet, so the keyboard and mouse work only in the console window, which keeps showing an emulated second display. Sound comes from the monitor's HDMI or DisplayPort audio." |
| `summary-resources`, `summary-disk`, `summary-changes`, `summary-kept` | GtkLabel | Section 3.8 texts |
| `summary-before-start` | GtkListBox | "Before the first start": readiness items with icons, status words and accessible names (SAF-09) |
| `summary-start-warning` | GtkLabel | The SAF-03 text when `preview.unguarded_start` and a `start-gpu-driver` ERROR exist |
| `summary-next` | GtkLabel | "Create defines the VM and does not start it. The Setup tab then guides the first start and the Windows installation." |
| `summary-warnings`, `summary-host`, `summary-problems` | GtkListBox | Warning, host and problem rows with icons and accessible names |
| `summary-access`, `summary-fix-access` | GtkLabel, GtkButton | Access problems, "_Fix Permissions..." |

Further ids: `wizard-retry` ("_Try Again") and `wizard-busy-icon` for a failed
worker, `host-ready`, `summary-start-text`, the section headings, and a list
for the problems of each page: `host-problems`, `resources-problems`,
`media-problems` and `gpu-problems`.

`.ui` rules:
- `<requires lib="gtk+" version="3.22"/>`;
- no deprecated widgets;
- handler names `on_bluevm_wizard_*`;
- every combo box and number field leaves "scroll-event" to its page
  (`on_bluevm_wizard_scroll`): in GTK 3 the mouse wheel would change its value.

The test `test_bluevm_ui_files_registered` globs `ui/bluevm*.ui`, so the file
must be registered in `ui/meson.build` and `po/POTFILES` in the same slice.

### 5.4 Navigation and validation

- **Forward.**
  - Clicking Forward reads the widgets into `WizardChoices`.
  - It runs `wizard.check_page` in a worker when the check calls libvirt or
    stats files (resources: the name lookup; media: volume lookups,
    `disk_users` and `os.stat`). Otherwise it runs synchronously.
  - Errors use `self.err.val_err(message, hint)`, the upstream pattern, and
    the wizard stays on the page.
  - Warnings show inline on the page. They do not keep the user there, so
    labels show them while the user chooses, in the words of `check_page`:
    `mem-warnings`, `cpu-warnings`, `iso-warnings`, `disk-warnings` and
    `gpu-readiness`. The list of the page has only what these labels do not
    say.
  - **Warnings about an ISO file (guiw-c1)** need the content of the file, and
    nothing reads it while the user types.
    - When a button has filled an ISO field, a worker runs `check_page` at once,
      and `iso-warnings` shows what it warns about for the two files. Errors
      still come on Forward. Without an active connection nothing runs.
    - Another path in a field takes away the warning about its own file only.
    - Forward stays on the page once for a warning that `iso-warnings` did not
      show before, as after a typed path. The field gets the focus, and the line
      above the buttons says that a second click on Forward continues.
  - After an error about the memory the hint names the largest custom size. When
    the host has too little memory for any size, it says instead that no choice
    on the page can help.
- **"Browse..." of an ISO field (gui-8)** opens the file chooser at once
  (`vmmErrorDialog.browse_local()`), because the user has downloaded the file and
  the storage browser does not show it.
  - Title, button and remembered folder are those of virt-manager's own dialog
    for an ISO file (`_BrowseReasonMetadata`).
  - It starts in the folder of the path in the field, else in the remembered
    one, else in the Downloads folder of the user, which GLib knows and which can
    be missing. A folder that the user cannot read counts for nothing.
  - "From a Storage Pool..." opens the storage browser for an ISO in a pool. The
    disk image field has only that browser.
  - On a remote connection a file of this computer is no use: "Browse..." opens
    the storage browser there, and "From a Storage Pool..." is hidden.
  - When the wizard has left the page before the file chooser ends, because the
    connection was lost, the choice is dropped. The storage browser closes then.
- **Entering the summary** starts `wizard.build_preview` in a worker.
  - Create is sensitive only when `preview.can_create`.
  - Any change on an earlier page drops the preview, because the generation
    counter increases.
- **New host facts.** The summary and a page check with an error refresh the
  storage pools and gather the host facts again. The choices stay, but a storage
  pool or a GPU that is not offered any more leaves none chosen: the window never
  chooses another one.
- **An error is checked a second time** in the same worker, with the new facts
  (POOL-1). So one click on Forward is enough after the user has made room for
  the disk, and the number in an error is the one that the page shows.
- **Back** is always possible, except on page 1 and during a Create job.
- **The host page** runs `hostcheck.run_host_checks(backend)`,
  `wizard.refresh_pools(backend)` and `wizard.gather_host_facts(backend)` in one
  worker when the wizard opens and on "Check Again". Forward is enabled when
  `check_page(PAGE_HOST)` has no errors.
- **Cancel or close (SAF-24).** When the choices differ from what the wizard
  suggested on this host (name, CPU split, virtio-win ISO, pool, disk size
  and GPU), the wizard asks first:
  `yes_no("Discard the choices for the new VM?")`. Then it hides and resets
  the choices. Nothing exists before Create, so there is nothing to clean up.
  During the Create job the async job dialog is modal.

### 5.5 Threading and async jobs (T-02, T-16)

- **Workers.**
  - All libvirt and file reads run in `self._start_thread(target,
    args=[backend, generation, ...])`.
  - Results return through `self.idle_add(self._done_cb, generation, result)`.
  - `_done_cb` drops results whose generation is stale, as
    `vmmBlueVMHostCheck` does.
  - An unexpected exception in a worker is logged with `log.exception` and
    shown inline (section 5.7).
- **Refresh of the storage pools (POOL-1).** A worker of the wizard reads the
  host facts with `_read_facts()`, which calls `wizard.refresh_pools()` first: a
  refresh can take a while, so it never runs in the GTK thread. Back and Cancel
  do not wait for a worker, so the next one can start while the last one still
  refreshes. A lock of the window lets one refresh end before the next begins.
  It opens after every error, also one that nobody expected, as when the
  connection is closed meanwhile: otherwise each later worker would wait without
  an end (POOL-N2). Only the workers take it. After a failed Create with a new
  disk, their refresh for the new summary can overlap with that of
  `_refresh_pool()` below. That does no harm (POOL-N5).
  - **Limit (POOL-N4).** Once the user has opened the storage browser of the
    wizard, the window can stand still for a moment after a refresh. That browser
    follows the pool that it shows, also while it is hidden, and makes its list of
    files again in the GTK thread ([S] virtManager/hoststorage.py,
    `_populate_vols()`). It was measured on the test driver, with 150
    microseconds more for each call of libvirt and on a busy computer: less than
    0.1 s with 20 files in that pool, up to 0.5 s with 300 and up to 2.7 s with
    1500. A browser that is still open also loses the file that is chosen in it.
    A pool with disk images has few files, so the program does nothing about it.
- **Busy state of the wizard.** While a worker runs, the spinner shows and
  Forward and Create are insensitive. Back and Cancel stay sensitive, and a
  Back click increases the generation.
- **Busy state of the Setup tab.** The VM list, the answers and the actions are
  insensitive while an answer is stored, a start is checked or an action runs,
  until the tab shows the VM after it. A refresh that is asked for meanwhile
  runs then. A refresh alone leaves the tab usable.
- **Create job.** The vmmAsyncJob contract matters here: [S] `cb_wrapper`
  turns an exception into `set_error(str(e), traceback)`, and the finish
  callback receives only `(error, details, *finish_args)`.

  ```python
  vmmAsyncJob(self._create_job, [preview, access_fixes], self._create_finished_cb,
              [preview], _("Creating the VM"), text, self.topwin,
              show_progress=True).run()

  def _create_job(self, asyncjob, preview, access_fixes):
      self._create_result = None
      try:
          self._create_result = wizard.create_vm(
              self.conn.get_backend(), preview,
              meter=asyncjob.get_meter(), access_fixes=access_fixes)
      except wizard.CreateError as e:
          asyncjob.set_error(e.message, "\n\n".join([e.details] + e.leftovers))

  def _create_finished_cb(self, error, details, preview):
      if preview.new_volume is not None:
          self.idle_add(_refresh_pool, self.conn, preview.new_volume.pool_name)
      if error:
          self.err.show_err(error, details=details)   # details never None: no traceback
          return
      self._close_after_create()
      self._on_created(self._create_result.uuid)
  ```

  - An expected `CreateError` never shows a traceback.
  - An unexpected exception keeps upstream's behaviour: its traceback is in
    the details expander, as a bug report.
- **The pool of a disk that blueVM made or deleted (gui-20).** virt-manager reads
  the volumes of a pool again only after a refresh. Until then its Delete dialog
  does not know the new disk: it cannot be ticked there, and the file stays
  behind without a word. So `_refresh_pool()` has virt-manager refresh the pool
  after every Create with a new disk, as upstream does after an installation. It
  does so after a failed one too, which can leave the volume behind and tells
  the user to delete the VM in the main window. The Setup tab does the same
  after Start Over, when that deleted the volume. A refresh that fails is only
  logged. `wizard.refresh_pools()` cannot do this too: virt-manager does not see
  its refresh on a connection without events of the storage pools.
- **Setup actions** (start, force off, finalise, restore, start over, reset)
  each have an `_Action` of their own, which says how the job ended:

  ```python
  class _Action:
      worker: _Worker          # func, its arguments and texts, done_cb(result)
      generation: int          # of the tab when the job started
      ok = False
      refused = True           # False for an error that nobody expected
      host_changed = False
      result = None

  action = _Action(worker, self._generation)
  vmmAsyncJob.simple_async_noshow(
      self._action_job, [action, self.conn.get_backend()], self, worker.failed,
      simplecb=False,
      errorcb=functools.partial(self._action_error_cb, action),
      finish_cb=functools.partial(self._action_done_cb, action))

  def _action_job(asyncjob, action, backend):
      try:
          action.result = action.worker.func(backend, *action.worker.args)
      except provisioning.GateChanged as e:
          action.host_changed = True               # check and ask again
          asyncjob.set_error(e.message, e.details)
          return
      except provisioning.ActionError as e:
          asyncjob.set_error(e.message, e.details)
          return
      except (provisioning.NotBlueVMError, provisioning.RecordError) as e:
          asyncjob.set_error(str(e), "")
          return
      except Exception as e:                       # logged too
          action.refused = False
          asyncjob.set_error(str(e) or type(e).__name__, traceback.format_exc())
          return
      action.ok = True
  ```

  - [S] `_simple_async_done_cb` calls `errorcb(error, details)` and then
    `finish_cb()` **unconditionally**, so `_action_done_cb` hands over the
    result only when `action.ok` is set.
  - `_action_error_cb` calls `show_err()` (section 5.7), except when
    `action.host_changed` is set: then it shows nothing, because a changed host
    is not an error.
  - The console opens only after a successful start of a VM with an emulated
    display. A failed start never shows a console.
  - When `action.host_changed` is set, `_action_done_cb` checks the VM and the
    host again and shows a second start confirmation (section 5.8) instead of
    an error.
  - **A job can outlive its connection.** When the connection is lost and comes
    back, the tab goes on without the job, and the user can start another
    action. The job that ends late still shows its own result or error, and the
    tab reads the VMs again. It does not end the busy state of the other
    action, give it a result or ask again.
  - The result's `notices` are shown with `show_info(modal=False)`, without
    those that the confirmation showed already. After a start they come before
    the console window, which then has the keyboard. After Start Over of a VM
    with folders that Fix Permissions opened, the undo commands and then the
    notices are in the Details of a dialog of
    `show_err(dialog_type=INFO, modal=False)`: `show_info()` cuts a text after
    512 characters and breaks the lines of the commands (gui-11). Its text says "QEMU can still search the folders that Fix
    Permissions opened. Open Details for the commands that undo this."
  - `vmmEngine`'s window counter is held while a job runs. Otherwise the
    application would exit with its last window, in the middle of a change.
- **The record of an action.** Finalise, Restore Setup Display and Start Over
  get the record that the confirmation was made from: the user agreed to its
  changes and to the volume that it names, and the functions of section 4
  check it against what libvirt has then. Start reads the record again: with
  an older one that has no steps, `start_vm` would take a later start for the
  first one and reset the firmware variables of an installed Windows. Force Off
  reads it too, and also stops a VM without a valid record.
- **Step ticks and report choices** use a plain worker that calls
  `provisioning.update_record`. After each action or tick, the tab
  re-evaluates in a worker. That worker reads the list of VMs, and the record
  and the stored XML of the chosen one. While this VM runs, it reads the live
  XML too, for the display hint. Otherwise it runs Host Check and the whole
  start gate, so that the banner and everything that blocks a start show before
  the user clicks Start.
- **After a successful start**, the tab asks the connection for a poll
  (section 4.8) and shows the notices. When the VM that was started has an
  emulated display (`has_emulated_display()` of the XML that the start check
  read, gui-13), it opens the console window at once:
  `vmmVMWindow.get_instance(self, vm)` with the lazy import of section 5.2,
  `activate_console_page()`, because the window can still show its details
  page, and `show()`. When the connection does not have the VM yet, this waits
  for "vm-added". The user then sees "Press any key to boot from CD or DVD" in
  time ([U]: the prompt timing on the reference host). Without such a display the
  window would show no picture, but it would take keyboard and mouse away from
  the Looking Glass client. Open Console opens it then too, after the question of
  section 5.6.
- **Meanwhile.** A dialog runs a nested main loop: when the connection or the
  chosen VM is gone after a confirmation, the answer counts as Cancel. It counts
  as it is when a lost connection is back by then, also while the tab still has
  no VM to show. A check or a changed host that comes after the user closed the
  window asks nothing and starts nothing.
- **Signal hygiene (T-16).**
  - When the selected VM changes, and in `_cleanup`, the tab calls
    `old_vm.disconnect_by_obj(self)` before it connects to the new VM.
  - A step toggle that fails is reverted under a `self._reverting` flag. The
    "toggled" handler returns at once while the flag is set, so the revert
    never writes.

### 5.6 Confirmations

Every confirmation is shown with `vmmBlueVMConfirm.confirm(conf)`
(`virtManager/bluevm/wizard.py`), which returns `[response, checked]`. It wraps
and scrolls the whole text: `ok_cancel()` and `warn_chkbox()` of upstream cut
it after 512 characters. When a checkbox is required, OK without
the tick does nothing, and the pure function refuses anyway (W-D20).
Cancel has the first focus: GTK would give it to the checkbox, and Enter would
tick it.

| Action | Text (key content) | Checkbox |
|---|---|---|
| Fix permissions (the wizard and the Setup tab) | "Let QEMU read %(path)s?" Details: "QEMU runs as user %(user)s and cannot open %(path)s, because it may not search these folders: %(dirs)s."; "blueVM first runs 'setfacl --modify user:%(user)s:x' on each folder. If that fails once, it uses 'chmod o+x' for that folder and every folder after it, which lets every user of this computer search them."; "To undo: 'setfacl -x user:%(user)s FOLDER', and 'chmod o-x FOLDER' where chmod was used. The Setup tab lists the folders."; "Alternatively, copy the ISO or the disk image into the storage pool folder %(pool_path)s, which needs administrator rights (for example 'sudo cp'), and choose it from the pool.", for the first qcow2-capable pool that is not below one of these folders or `/dev` | "Don't ask about these folders again" (upstream perms-fix-ignore; the warning stays). In the Setup tab there is no checkbox and no advice to copy the file: the button waits for a click, and the VM has its files already |
| Create | "Create the VM '%(name)s'?" Details: <br>- a new volume: pool, name and size, "it grows as Windows writes, up to %(gib)d GiB; the pool has %(free)s free", and for a size above the room "this disk can grow until it fills this computer's storage"; "if Create fails, blueVM deletes this volume again unless the new VM still refers to it"; <br>- an existing disk: "Windows Setup can erase everything on %(path)s", and with other users "the VMs %(names)s also use it"; <br>- "Create defines the VM. It does not start it and does not touch the GPU."; <br>- the "Before the first start" errors; <br>- the SAF-03 text when the start is unguarded; <br>- the warning count; <br>- unfixed access problems: "the first start fails until QEMU can read %(path)s", and once at the end "Click Cancel, then Fix Permissions." while the summary offers that button (gui-10) | none (the disk ticks are on the media page) |
| Start | "Start '%(name)s' and give it the NVIDIA GPU?" Details: <br>(1) "libvirt gives the GPU functions %(addresses)s to the VM while it runs. The GPU stays reserved for VMs (vfio-pci) afterwards; the host display is not affected."; <br>(2) "%(gib)d GiB of memory is locked in huge pages while the VM runs. The host keeps about %(host)s."; <br>(3) recovery, local: "If the host desktop stops responding: switch to a text console (Ctrl+Alt+F3), log in, and run 'sudo virsh -c qemu:///system destroy %(vm)s'. Write it down before the first start."; remote: "If the remote host stops responding, use that host's own console and run 'sudo virsh -c qemu:///system destroy %(vm)s' there. Write it down before the first start." `vm` is the name of the VM, or its UUID when `virsh` could read the name in another way (SAF-11). With `sudo`, because a text console has no window that asks for the password; <br>(4) "If the start fails, the VM stays shut off and you can try again."; <br>(5) the gate warnings and "not checked" items, each with its advice. <br>The second question after a changed host starts with "The host changed since you confirmed the start. Check the new list and confirm again." | Remote only, required: "I checked on the remote host that it keeps its own display, disks and input, and that no host driver uses these devices" |
| Open Console, only without an emulated display | "Open the console of '%(name)s'?" Details: "The console has no picture now, and it takes keyboard and mouse away from Looking Glass if that is open." (gui-13) | none |
| Force off | "Force off '%(name)s'?" Details: "Force off ends the VM at once, like pulling the power cable. Unsaved work in Windows is lost. Use it before Windows Setup copies files, when Windows does not respond, or when the VM is paused." | none |
| Finalise | "Change the devices of '%(name)s'?" Details: the plan texts and notices; "The VM must stay shut off. Its UUID, firmware variables (NVRAM) and TPM state are not changed."; "If Windows uses BitLocker, it may ask for the recovery key after this change (unverified); keep the key at hand."; LG only: "Restore Setup Display undoes the display change." | none |
| Restore display | "Give '%(name)s' the emulated %(model)s display again?" Details: "Use it when the NVIDIA picture does not work, for example to reach the firmware setup. Finalise again afterwards." When the record has no setup video: "blueVM uses a standard VGA display, because the setup record does not name one." | none |
| Reset record | `none`: "Start a setup record for '%(name)s'?" `invalid`/`mismatch`: "Start a new setup record for '%(name)s'? blueVM forgets the checklist answers." Both: "The VM itself does not change." | none |
| Start over | "Delete the VM '%(name)s'?" Details: "This deletes its definition, its firmware variables (NVRAM) and its TPM state. The setup steps do not show that Windows is installed. If it is, what Windows keeps there is lost too, for example the TPM keys of BitLocker and Windows Hello."; "blueVM never deletes disk images you chose yourself." When `start_over_allowed()` does not hold (GTK never shows the dialog then), the first detail text is: "This deletes its definition, its firmware variables (NVRAM) and its TPM state. If Windows is installed in this VM, what Windows keeps there is lost too, for example the TPM keys of BitLocker and Windows Hello." | Only with `record.created_volume`: "Also delete the disk volume blueVM created: %(path)s" (default off) |

### 5.7 Errors and text rendering

- **Validation:** `val_err` (section 5.4).
- **Worker failures** (an unexpected exception in a worker):
  - an inline error line on the page, where `wizard-busy` or `setup-busy` turns
    into an error line with an icon;
  - a "Check Again" or "Try Again" path. In the Setup tab it runs the worker
    that failed, so an answer that was not saved is saved then, and it drops
    the host capabilities that the connection caches;
  - the traceback goes to the log (`log.exception`), never to a label.
- **Action failures:** `show_err(summary, details=..., text2=...)` through the
  async job contract of section 5.5. `details` is never None, so no traceback is
  added. [S] The dialog hides `details` behind an expander and cuts every other
  text after 512 characters, so `text2` has the details when they fit, and else
  their last paragraph, which says what to do. When the hook of blueVM refused a
  start, `text2` has only what the hook says, and `details` the whole text of
  libvirt (gui-3).
- **`last_error`** shows in the Setup tab (`setup-error`) until the next
  successful action on this page, rendered with `set_text` (SAF-13). An error of a
  start does not show while the VM runs (gui-19). Its time is in the time zone of
  the user, or in UTC when that zone has no such time.

### 5.8 Setup tab (`ui/bluevm-setup.ui`, `virtManager/bluevm/setup.py`)

`vmmBlueVMSetup(conn, topwin, open_wizard_cb)` exposes `top_box` (like the
Host Check page), `select_vm(uuid)` and `refresh()`.

| Id | Widget | Purpose |
|---|---|---|
| `setup-top-box` | GtkBox | Page root |
| `setup-vm-combo` | GtkComboBoxText | blueVM VMs (`list_setup_vms`), id = uuid; "(read-only)" suffix. The text of a long name is ellipsized in the middle, because the window would grow with it, and is the tooltip too |
| `setup-new` | GtkButton | "_New Windows VM..." |
| `setup-empty` | GtkLabel | "No blueVM VM on this connection yet. Click New Windows VM to create one." |
| `setup-scroll`, `setup-viewport`, `setup-vadjustment` | GtkScrolledWindow, GtkViewport, GtkAdjustment | Everything about the VM from here to `setup-access-fixes`, hidden without one. It scrolls to the widget with the focus |
| `setup-banner`, `setup-banner-icon`, `setup-banner-text` | GtkBox, GtkImage, GtkLabel | The SAF-03 banner (`SetupView.banner`), shown only when set |
| `setup-state` | GtkLabel | The stage and `state_text`, for example "Install Windows. The VM is shut off.", and `read_only_reason` |
| `setup-display-hint` | GtkLabel | `SetupView.display_hint` (SAF-18), here so that it shows without scrolling |
| `setup-error-box`, `setup-error-icon`, `setup-error` | GtkBox, GtkImage, GtkLabel | `last_error`, with its action and time |
| `setup-blocking-box`, `setup-blocking-label`, `setup-blocking` | GtkBox, GtkLabel, GtkListBox | "This keeps the VM from starting:", and one row per blocking gate item with its text and advice. Items that the same change repairs share a row, such as the functions of the GPU: the title of the card once, a line for each function, and the advice once. Shown while the tab offers Start |
| `setup-blocking-buttons`, `setup-fix-access`, `setup-host-check` | GtkBox, GtkButton, GtkButton | "Fix _Permissions...", only with a `start-access` item (gui-10): the question of section 5.6, `fix_access()`, the folders in the record of the VM, and then a new check. "_Open Host Check" |
| `setup-checklist` | GtkBox | The stages and the steps. Hidden without a valid record, like the result |
| `setup-stages` | GtkListBox | One row per stage: status icon, title and "Done", "Now" or "Later"; accessible name "stage <id>". The current stage is selected, and the user can choose another one |
| `setup-steps-title`, `setup-steps-note` | GtkLabel | The selected stage, and "Finish '%(stage)s' first." for a later one |
| `setup-steps` | GtkBox | Step widgets made in code for the selected stage: GtkCheckButton (confirm), GtkComboBoxText on/off/unknown (report), GtkComboBoxText pass/fail/skip (result), a GtkLabel with what to click (action), each with its help text in a GtkLabel. The first entry of a report or a result is "Not answered yet", which takes the answer back. ATK names `setup-step-<id>`. The security stage adds the `setup-build` GtkEntry. |
| `setup-result` | GtkLabel | `SetupView.result_text` and the open items (SAF-19) |
| `setup-access-fixes`, `setup-access-fixes-text` | GtkExpander, GtkLabel | "Folder permissions blueVM changed" and the undo commands (SAF-14) |
| `setup-spinner`, `setup-busy-icon`, `setup-busy`, `setup-retry` | GtkSpinner, GtkImage, GtkLabel, GtkButton | The line above the actions: what the tab is doing, or what failed, with "_Try Again" (section 5.7) |
| `setup-actions` | GtkButtonBox | `setup-start`, `setup-console`, `setup-force-off`, `setup-finalize`, `setup-restore-display`, `setup-reset`, `setup-start-over`. Labels, visibility, sensitivity and tooltips come from `SetupView.actions`. |

**Keyboard and mouse:**
- After an action the focus goes back to a button, to Open Console after a
  start, and never to an answer. Windows Setup asks for a key right after the
  start, and a key that arrives here would change the answer.
- Tab leaves the list of stages from any row, and the arrow keys choose a
  stage. GTK would go through all rows and select each one.
- The mouse wheel moves the page also over an answer. In GTK 3 it would change
  the value of the combo box.

**Signals:**
- the connection's "vm-added" and "vm-removed" refresh the list. After its
  "state-changed" the tab reads the VMs again or, while the connection is not
  active, shows none and says why;
- the selected `vmmDomain`'s "state-changed" re-evaluates the tab, after the
  old VM's handlers were disconnected (section 5.5);
- all signals of one moment lead to one refresh. While the window is closed
  they lead to none, because the tab is read when the window opens;
- a step toggle calls `provisioning.update_record(... with_step/without_step
  ...)` in a worker. While the worker runs, the step widgets are insensitive.
  On failure the toggle is reverted under the `_reverting` flag.

**Start** runs in this order:
1. A worker calls `hostcheck.run_host_checks(backend)`, reads the stored XML
   and the record of the VM, and calls
   `provisioning.evaluate_start_gate(...)`.
2. Back on the GTK thread:
   - if blocking items exist, `setup-blocking` lists them with their advice and
     action text, and `val_err` shows as much of that as fits into 512
     characters (section 5.7). There is no "start anyway";
   - otherwise the Start confirmation appears. OK without the required tick
     starts nothing, and `val_err` says what to do first.
3. `provisioning.start_vm(..., shown_gate=gate, acknowledged=checked)` runs as
   a setup action. It re-runs the checks itself (SAF-10).
4. After `GateChanged` the tab starts at step 1 again, and the confirmation says
   that the host changed. The gate of the exception is not used: it describes
   the host, and the VM can have changed too.

**Fix Permissions** (gui-10) is a setup action like the others. It asks the
question of the wizard, runs `wizard.fix_access()` with the `AccessProblem`
objects of the gate and adds the folders to the record, so that the tab lists
them with the way back. When a folder stays closed, a dialog has the command for a
terminal in its Details: "sudo setfacl --modify user:qemu:x FOLDER". Then the
start check runs again, as after every action.

### 5.9 Translation, accessibility and lint

- **Strings.** Every user-visible string goes through `_()`, and counts use
  `ngettext`. Every string with more than one placeholder uses named
  placeholders (test_dist runs xgettext without warnings). Formatting happens
  **after** `_()`/`ngettext()`, never inside the call (ruff INT003; T-18).
- **Registration.** The new `.py` and `.ui` files go into `po/POTFILES` and
  the meson lists in sorted position (section 2).
- **Accessible names.** Every interactive widget has an untranslated ATK name
  equal to its id. Generated rows get accessible names and descriptions from
  pure helpers, so tests can assert them.
- **Status.** Status is never shown by colour or icon alone; the label text
  carries it.
- **Lint (T-18).** [V] `tests-lintprobe.out` shows four rules the plan would
  have tripped:
  - Nothing is named `help`: neither an argument nor a field.
    `StepDef.help_text` avoids ruff A002 and pylint W0622.
  - `raise ... from e` inside `except` avoids W0707.
  - Unused GTK handler arguments match `ignore.*|.*_ignore|_.*` (.pylintrc:32).
  - The GTK test files carry the module-level
    `# pylint: disable=protected-access` and `no-member` used at
    `tests/test_bluevm_ui.py:29,33`.

---

## 6. Testing

### 6.1 Rules that apply to every test

- **URIs and host files.** Only `__virtinst_test__test://...` URIs. No real
  libvirt URI, and no real host file: `HostFS` is always a fake root under
  `tmp_path`, and local storage paths are real files under `tmp_path`.
- **Connections (T-11).**
  - Each test opens a fresh `utils.URIs.openconn(uri)`. That gives a fresh
    virConnect with fresh test-driver state ([S] tests/utils.py:132-181).
  - The parsed objects of a URI's first poll (`fetch_all_domains`,
    `fetch_all_pools`, `fetch_all_vols`) are shared between connections. So:
    - never mutate objects returned by `fetch_all_*()`;
    - runtime-defined domains are invisible to `fetch_all_domains()` and
      `DeviceDisk.path_in_use_by()`. In-use tests therefore use static
      fixture domains or the parsed guest, or replace the lists of their own
      connection. Only `disk_users(fresh=True)`, so Start Over and the last
      check of Create, sees runtime objects.
  - `listAllDomains`, `lookupBy*` and `storageVol*` are live and see
    runtime objects.
- **Fixture domains (T-03).** Static fixture domains are never mutated. They
  have fixed UUIDs other than the predictable
  `00000000-1111-2222-3333-444444444444`. A clone or a second VM defined on
  one connection gets an explicit `guest.uuid`.
- **No real access checks or fixes (T-09).** An autouse fixture in
  `tests/test_bluevm_provisioning.py`, `tests/test_bluevm_wizard.py` and
  `tests/test_bluevm_diskusers.py` monkeypatches four functions with stubs that
  call `pytest.fail`:
  - `DeviceDisk.check_path_search`;
  - `DeviceDisk.fix_path_search`;
  - `diskbackend.set_dirs_searchable`;
  - `diskbackend.is_path_searchable`.

  The GTK test files of W4 and W5 use the same fixture.
- **Both XML backends (T-19).** The record-survival, finalise, restore and
  compare-file tests run under both XML backends, through the `xml_backend`
  fixture in `tests/bluevm_testutil.py`. Fixtures of `test_bluevm_profile.py`
  are not visible to other modules, and `conftest.py` is upstream.
- **Wrappers.**
  - `monkeypatch.setattr(conn, "defineXML", wrapper)` works, because
    MagicURI sets `defineXML` per connection instance ([S]
    virtinst/uri.py:212-224).
  - Domain wrappers (`RecordingDomain`, `FailingDomain`) wrap a real
    test-driver domain and forward everything else.
- **Pure files stay pure.** Pure test files import neither `virtManager` nor
  `gi.repository.Gtk`. Each of W1, W1b and W2 adds an import-hygiene test for
  its own module, in its own test file. A subprocess imports
  `virtinst.bluevm.provisioning` (W1), `virtinst.bluevm.diskusers` (W1b) or
  `virtinst.bluevm.wizard` (W2) and asserts that neither `virtManager` nor
  `gi.repository.Gtk` is in `sys.modules`. For W1b it also asserts that no other
  blueVM module is, because `provisioning.py` imports it. virtinst itself loads
  gi for Libosinfo, so the test does not assert on `gi`.
- **No skips.** No `pytest.skip` or `xfail`.

### 6.2 Fixtures and shared helpers

**`tests/data/testdriver/bluevm-wizard.xml`** (W1) is modelled on the
reference host. W1 adds every object that W1 and W2 need (T-17).

- **Node.** `<memory>32559108</memory>` (KiB) and one NUMA cell.
- **PCI devices.** IDs come from the PCI ID database [D]; confirming them with
  `lspci -nn` on the reference host is [U].
  - The AMD Cezanne iGPU 1002:1638 at 0000:0a:00.0, and its HDMI audio
    1002:1637 at 0000:0a:00.1.
  - The RTX 3070 Ti 10de:2482 at 0000:01:00.0, and its audio function
    10de:228b at 0000:01:00.1. They are in IOMMU group 1 with only the PCIe
    dummy host bridge and the GPP bridge, which are allowed peers, as in
    `bluevm-amd.xml`.
  - An NVMe controller (class 0x010802) at 0000:02:00.0.
  - A second NVIDIA GPU 10de:2482 at 0000:04:00.0/.1 that shares its group
    with a USB controller (class 0x0c0330) at 0000:05:00.0, so it is not
    ready.

  libvirt's test driver drops `<driver>` from this file. Tests that need
  drivers, classes or boot_vga pass a `FakeHostTree`.
- **Pools.**

  | Pool | Type | State | Contents |
  |---|---|---|---|
  | `default` | dir | active | Target `/bluevm-images`, a fake path that must not exist on test machines, so nothing is read. Fixed UUID; available 120 GiB. Volumes: `Win11_24H2_x64.iso` (iso), `virtio-win.iso` (iso), `existing.qcow2`, `used.qcow2` (disk of `plain-vm`), `busy.qcow2` (disk of the running `busy-vm`), `shared.qcow2` (disk of `clone-vm`), `base.qcow2`, and `overlay.qcow2` whose `<backingStore>` is `base.qcow2` |
  | `small` | dir | active | Available 50 GiB (SAF-05) |
  | `isos` | dir | active | `other.iso` |
  | `offline` | dir | **inactive** | (T-13) |
  | `blockpool` | logical | active | One `<volume type='block'>` `winpart`, path `/dev/bluevm-vg/winpart` (SAF-01) |

- **Networks.** `default` is active. `isolated` is **inactive** (T-13,
  SAF-24).
- **Static domains.** Each has a fixed UUID. Each is shut off through
  `<test:runstate>5</test:runstate>` unless noted, because [V] static domains
  run by default.

  | Domain | Content |
  |---|---|
  | `plain-vm` | No marker; disk `used.qcow2` |
  | `busy-vm` | No marker; disk `busy.qcow2`; **running** |
  | `clone-vm` | No marker; disk `shared.qcow2` |
  | `win11-recorded` | Marker v1 and a valid record v1 at stage drivers |
  | `win11-newer` | Marker version 2 |
  | `win11-norecord` | Marker v1, no record |
  | `win11-badrecord` | Marker v1 and an invalid record |
  | `win11-futurerecord` | Marker v1 and a record of version 2 |
  | `win11-mismatch` | Marker v1 and a record whose uuid differs |

- **URIs** (helpers in `tests/bluevm_testutil.py`):
  - **main:** `__virtinst_test__test://<bluevm-wizard.xml>,predictable`
    plus `,fakeuri=qemu:///system,caps=<kvm-x86_64.xml>,domcaps=<kvm-x86_64-domcaps-latest.xml>`;
  - **session:** `fakeuri=qemu:///session`;
  - **remote:** `fakeuri=qemu+tls://fakeuri.example.com/system`;
  - **non-QEMU:** the file without `fakeuri`, for T-20.

  `predictable` keeps UUIDs and MACs stable for the compare files.
- **Topology (T-12).** Tests pass `topology=topo("amd-6c12t-apu.xml")` to
  `gather_host_facts`. Without it, the topology would come from the fake kvm
  caps (8 CPUs) ([V] tests-probe:11-12).

**`tests/bluevm_testutil.py`** (W1) holds the shared pure helpers. W2 uses
them and does not edit the file. W2's own helpers live in
`tests/test_bluevm_wizard.py`.

- `wizard_uri(variant)` and `topo(name)`.
- `FakeHostTree(root)`, modelled on the `_FakeHost` of
  `tests/test_bluevm_hostcheck.py`. It writes:
  - `/proc/meminfo`;
  - `/sys/kernel/mm/hugepages/hugepages-2048kB/{free,resv}_hugepages`;
  - PCI devices with `class`, a `driver` link and `boot_vga`.

  It returns `HostFS(root)`.
- The `xml_backend` fixture, copied from `tests/test_bluevm_profile.py`. A
  test module imports it with `# noqa: F401`.
- `RecordingDomain(dom, accept=...)`, which records the flags of `undefine*`
  and `createWithFlags` and can accept or raise.
- `FailingDomain(dom, method, error)`.
- `counting(obj, name)`, which wraps a method and counts its calls.
- `state_snapshot(conn)` (T-13). It records pools (active, autostart,
  persistent, volume names), networks (active) and domains (names,
  `XMLDesc(INACTIVE|SECURE)`, both metadata namespaces, `isActive`).
- `FORBIDDEN_XPATHS` and `FORBIDDEN_TEXT`, copied from
  `test_bluevm_profile_no_disguise` with the comment "keep in sync".
- `forbid_real_access(monkeypatch)`, which backs the autouse fixture of
  section 6.1.

**Compare files** (W1). Each is generated under both XML backends.
- **`wizard-install.xml`** is `build_guest(...).get_xml()` for the reference
  choices:
  - GPU 01:00.0/.1;
  - 24 GiB with a host total of 32,559,108 KiB;
  - the amd-6c12t-apu topology (10 vCPUs);
  - LG 1920x1080 and `setup_display=True`;
  - the disk `existing.qcow2` and both ISOs.
- **`wizard-final.xml`** is the XML after `apply_plan(plan_finalization(...))`
  on `parse_guest(install_xml)`.
- **`wizard-final-direct.xml`** is the same for direct mode: the VGA is kept
  and only the DVDs are removed.

These are virtinst output, not test-driver output: [V] the fake qemu URI
rewrites the domain at define time (type test, arch i686). The comparison
goes through `utils.diff_compare`, which supports `--regenerate-output`.

### 6.3 W0 tests (only with O-W17)

The W0 changes in `tests/test_bluevm_profile.py`:
- `_hostdev_addresses` expects `managed` False on every hostdev of every
  build.
- The compare files `profile-default.xml` and `profile-install.xml` are
  regenerated, and the diff shows only `managed="no"`.
- A new test defines the build on the test driver and asserts
  `managed='no'` in the stored XML ([V] final_probe P6).

All other profile tests pass unchanged.

### 6.4 `tests/test_bluevm_provisioning.py` (W1)

**Record:**
- **Round trip.** Every field, including `access-fix`. The text contains no
  prefix and no namespace. The order is stable. Escaping and truncation of
  the error and build text work.
- **Invalid input** raises `RecordError` (SAF-13):
  - structure: a wrong root; a missing, zero or non-integer version; a
    missing or malformed uuid; an unknown element; an unknown attribute;
    malformed XML;
  - forged values: `setup-video="qxl"`, `role="other"`, a second `windows`
    media, `bus="virtio"`, `target="vda"`, a source with a control
    character, a relative created-volume path, a user `root;x`;
  - steps: a duplicate step id; a report value `maybe`; a confirm value
    `on`; `build` on a confirm step;
  - errors: an unknown error action, and an error text over
    `MAX_ERROR_CHARS`.
- **Unknown steps.** An unknown step id with a valid value is kept on rewrite
  (T-20).
- **Too new.** Version 2 raises `RecordTooNew`, and `write_record` refuses a
  record with a different version.
- **Migration.** `_MIGRATIONS` and `RECORD_VERSION` are monkeypatched for v1
  to v2. The test checks four things:
  - a v1 record reads as v2;
  - the read made no `setMetadata` call (counting wrapper; T-20);
  - the next write stores v2;
  - a missing link in the chain raises `RecordError`.

  This only works because the globals are read at call time.

**Store** on the main URI with a runtime blueVM domain:
- **Shut-off VM.** A CONFIG write and read work, and the marker element is
  unchanged after the write.
- **Running VM.** After `dom.create()`, a LIVE|CONFIG write is read back from
  CONFIG.
- **Missing record.** Reading gives None (code 80).
- **Upstream redefine.** `parse_guest`, then `get_xml`, then `defineXML` keeps
  the record, under both backends.
- **Listing parser.** `record_from_domain_xml` equals `read_record`.

**Refusal matrix (T-07, W-D4).** One parametrised test.

- **Actions:**
  - `write_record`, `update_record`, `force_off`, `apply_finalization`,
    `restore_setup_display`, `discard_vm`;
  - `reset_record`, except for the mismatch target, which reset exists to
    repair;
  - `start_vm`, with `shown_gate=StartGate(items=[])` and `run_host_checks`
    stubbed.
- **Targets:**
  - `plain-vm`;
  - `win11-newer`;
  - a transient runtime domain (`conn.createXML` of a marked XML);
  - a runtime blueVM domain passed a record whose uuid differs.
- **Each case must:**
  - raise `NotBlueVMError`;
  - leave `XMLDesc(INACTIVE|SECURE)` and the metadata of both namespaces
    unchanged;
  - leave `isActive` and `isPersistent` unchanged, with the domain still
    present;
  - make no `create`, `createWithFlags`, `destroy`, `undefine*` or
    `setMetadata` call, as a `RecordingDomain` shows.
- **Extra case.** `start_vm` with a non-blocking gate on a running blueVM VM
  is refused without a `create()` call.

**`evaluate`:**
- **First start.** A new record gives stage install, and Start is enabled
  when the VM is shut off.
- **Walk.** A full walk through all stages in both display modes.
- **Going back.** Unticking an earlier step moves the current stage back.
  Steps of later stages are disabled.
- **Implied steps.** `start-install` is implied by an active VM.
- **Finalize from the XML.** Finalize completion is derived from the XML,
  which covers a crash after the define.
- **States (SAF-16).** For each state — running, paused, suspended,
  stopping, crashed and shut off — the test checks which actions are enabled.
  Force Off is enabled in every active state, and the paused `state_text` is
  present.
- **Start-over (SAF-07).** It is visible while the record holds only
  `start-install`, `boot-from-dvd` and `storage-driver`. It is hidden, with
  the upstream-Delete tooltip, after any later answer (each catalogue step
  after `storage-driver`, in both display modes), after `restore-display`,
  after an unknown step id, after `windows-installed` was unticked while
  later answers stay, after a finalize entry, and on a finalised XML without
  an entry. It is also hidden for an adopted record after Set Up This VM and
  after Reset Setup Record, both with no answers and with `start-install`
  and `boot-from-dvd` answered, and on a read-only VM with a valid record. It
  is hidden for the `none`, `invalid`, `too-new` and `mismatch` states.
- **Restore display (SAF-17).** It is offered on a finalised LG XML with a
  record, on an adopted final XML (model `vga`), and never in direct mode.
- **Result wording (SAF-19).** Off or unknown reports, failed tests and
  skipped tests give the "not confirmed as working" wording with the right
  count, also when nothing failed (gui-14). "Setup finished" appears only when
  everything is `on`/`pass`.
- **Error of a start (gui-19).** It is hidden while the VM runs, and the errors of
  the other actions are not. `write_record` drops it only then.
- **Console (gui-13).** `console_after_start` follows the XML that the VM runs
  with, else the stored one, in both display modes.
- **Help texts (gui-22).** The two steps that install a driver say where it is.
- **Banner (SAF-03).** The banner is set with a nouveau readiness ERROR, a
  managed hostdev and no hook result. It is unset with a `hook` OK result,
  and unset with `managed='no'`.
- **Display hint (SAF-18).** Port and address come from a live XML with
  `<graphics type='spice' port='5900'>`.
- **Read-only reasons.** The reasons for too-new, invalid and mismatch
  records.

**Readiness and start gate:**
- **Relevance.**
  - A plain id is kept.
  - `gpu-iommu:` with a VM address is kept; with another address it is
    dropped.
  - An unknown `x:y` id is kept.
  - An unknown status is treated as WARNING.
  - `action` is read with getattr. A result object with an `action`
    attribute shows it, and a `CheckResult` without one works.
- **Connection and VM state.** A session URI gives ERROR, and so does a
  running VM.
- **Network (SAF-24).** The items come from the guest's interfaces:
  - `default` active is OK;
  - an interface on `isolated` (inactive) is ERROR;
  - an interface on a missing network is ERROR.
- **Names of the ISO (W1b).** The recorded ISO is found in the drive with extra
  slashes on every connection, and through a link on a local one: when Create
  makes the record, at the start gate and in the finalisation. Another ISO is
  not.
- **Media (T-20).**
  - A volume source is OK.
  - A local source missing in the fake tree is ERROR.
  - On the remote URI, a non-volume source is ERROR.
  - On a local test connection without HostFS, the item is INFO.
- **PCI functions (SAF-02).** The test uses a FakeHostTree and one parametrised
  table:

  | Function | Expected |
  |---|---|
  | display on nouveau, managed | ERROR `start-gpu-driver` |
  | display on vfio-pci | OK |
  | slot audio on snd_hda_intel, managed | WARNING |
  | slot audio on snd_hda_intel, `managed='no'` | ERROR |
  | iGPU 0a:00.0 on amdgpu added as a hostdev | ERROR |
  | iGPU audio 0a:00.1 (outside a GPU slot) | ERROR |
  | NVMe 02:00.0 on nvme | ERROR |
  | USB controller on xhci_hcd | ERROR |
  | no driver, managed | OK |
  | no driver, `managed='no'` | ERROR |
  | `boot_vga=1` | ERROR `start-boot-vga` |
  | device missing in sysfs | ERROR |
  | no HostFS | INFO |

- **The card (gui-9).** In the start gate both functions of the card have its name
  and the short hand-off text, on a host driver, without one and unmanaged. The
  name comes from libvirt's text in brackets, from its whole text, or from the
  ids. A device that `setup-vfio` does not take keeps its address as title.
- **Another VM with the card (gui-18).** One ERROR with its name while it runs, on
  the main and the remote URI, also when it has only one function of the card. Two
  such VMs give two. None while it is off, for the VM itself, for a VM with another
  device, or for one that is gone when blueVM reads it.
- **Folders (gui-10).** An ERROR for each disk and DVD drive in a closed folder,
  with the `AccessProblem` for the button. None for a file that is not there, on
  a remote connection or without a HostFS. In a folder that keeps the user out too
  the ERROR names it and the folders in it, and `start-media` is INFO. Nothing
  blocks when only those in it are left, and the Start confirmation names the ISO
  that was not checked.
- **A card that no VM can have yet (S7N-01 in FASE4-BLUEVM-HOST.md).** Each
  function of a GPU with a USB controller keeps the id and the status of the
  table and gets the advice to take the whole card out of the VM: with
  `managed='no'` and `managed='yes'`, with and without a `gpu-binding` result,
  with the controller on a host driver, on `pci-stub` or on none, in the last
  function of the slot (U-2), and when the VM leaves it out. `start-boot-vga`
  has that advice for such a card, and else names the firmware setup (U-1).
  Such a controller in another slot, on vfio-pci or in a card of another maker
  changes no text, and neither does the serial bus controller of a card alone.
- **Remote (T-10).**
  - With a recording HostFS on the remote URI: zero reads, a
    `start-hostdev-remote` INFO, and `needs_ack` set.
  - `local_hostfs` is never called (monkeypatched to fail).
- **Huge pages.**
  - With a FakeHostTree: enough pages is OK, a shortfall is WARNING, and
    `resv_hugepages` is subtracted.
  - A shortfall with a `hook` OK result is INFO (SAF-09). With one that says
    that the hook is not there it is ERROR, and without one a WARNING that names
    the command once (gui-4).
  - Without a HostFS on the test driver: `ncells = getInfo()[4]` = 1, and 7
    pages from `getFreePages` give WARNING (T-12).
  - A failing source gives INFO.
- **Memory (gui-4).** For 30 combinations of the memory of the host, how much of
  it is free, and the free huge pages, the item is there exactly when the hook
  itself (`qemuhook.prepare_pages()`) refuses the start, and with the same reason.
  The hook takes the size that the advice names, and no GiB more. The item does
  not change `signature()`.
- **Disks (SAF-01).** `start-disk` is ERROR for:
  - a `<disk type='block'>`;
  - a `type='file'` disk with a source under `/dev/`;
  - a `hostdev type='scsi'`.

  A read-only block disk is not flagged. A USB hostdev gives the
  `start-usb` WARNING. Other names of a device are ERROR too (W1b): `//dev/sda`,
  `/dev//sda` and `/x/../dev/sda` on every connection, and on a local one a link
  to a device or to `/dev`, and a device node elsewhere. `/devel/x.img` and
  `/dev/../images/x.img` are not flagged.
- **Unguarded starts.** `start_paths_unguarded` is tested on the matrix of
  managed and `managed='no'`, with and without a `hook` OK result.

**Lifecycle:**
- **Blocked.** `start_vm` refuses when the fresh gate blocks, and the VM stays
  shut off.
- **Start.** On the test driver the start succeeds, the step is written and
  `last_error` is cleared.
- **Gate changed (SAF-10).** `run_host_checks` is monkeypatched to return a
  new WARNING after confirmation. `start_vm` raises `GateChanged` carrying the
  new gate, and the domain wrapper saw no create call. A gate that now
  blocks raises `ActionError` without a create call.
- **Acknowledgement (T-10).**
  - On the remote URI without `acknowledged`, `ActionError` is raised before
    any `create`.
  - With it, the start proceeds.
- **First start (SAF-15).**
  - On the test driver, `createWithFlags(RESET_NVRAM)` fails with code 8
    ([V]). The fallback `create()` runs, and a notice is returned.
  - A `RecordingDomain` that accepts the flag records it, and
    `reset_nvram` is True.
  - An adopted record, or a record with step entries, uses `create()`
    directly.
- **Failed start (T-14 b).** A `FailingDomain` raises `libvirtError` from
  `create()`, and `last_error` is written. When `setMetadata` fails too,
  `ActionError.message` still carries the start failure and the details name
  the record failure.
- **Refused by the hook (gui-3, gui-5).** `hook_reason()` takes what follows
  "blueVM hook: " in the text of libvirt, up to the end of the line. The record
  has only that, the details have everything, and no sentence sends the user to
  the Host Check. After another error that sentence comes only when a result of
  this start's Host Check is a warning, an error or unknown.
- **Started, record write failed (T-14 a).** `create()` succeeds and
  `setMetadata` fails. `StartResult.notices` names the checklist, the VM is
  active, and no exception is raised.
- **Force off.** It works in the running and paused states, and refuses
  `plain-vm`.

**Discard (T-04, SAF-06, T-15):**
- **Flags.** A `RecordingDomain` that accepts the first call shows:
  - on an XML with an explicit `<nvram>`, a first call with
    `NVRAM|TPM|CHECKPOINTS_METADATA|MANAGED_SAVE|SNAPSHOTS_METADATA`;
  - without `<nvram>`, the same call without the NVRAM bit;
  - `undefine_level == "full"` in both cases.
- **Real test driver.**
  - Without `<nvram>`: the full step fails with code 8, and the reduced step
    works (`undefine_level == "reduced"`, TPM state in `may_remain`).
  - With an explicit `<nvram>`: the plain step works, and the NVRAM path is
    in `may_remain`.
- **All steps fail.** `undefined` is False, the VM is still defined, no volume
  is deleted, and the notice says "still defined".
- **Started during the delete (SAF-06).** A wrapper starts the VM just
  before `undefineFlags`. The domain becomes transient and stays visible by
  UUID ([V]). The volume is kept, and the "runs until it stops" notice is
  returned.
- **Another VM uses the volume.** A runtime blueVM VM whose record names
  `shared.qcow2` as its created volume, while the static `clone-vm` uses it.
  The volume is kept.
- **Other names of the volume (W1b).** A second VM, `win11-nvidia-2`, keeps the
  volume on the main and the remote URI and with both XML backends, shut off
  and running, when it names the volume:
  - with the same text, or with extra slashes or dots in it;
  - by pool and volume, also when the pool is stopped, so that the disk has no
    path;
  - through a link to the file or to its folder, or when the pool itself has the
    link and the VM the real path (main URI). On the remote URI nothing is
    looked up on this computer;
  - in an argument for QEMU. The test driver does not store one, so this VM is
    only in the lists of the connection.
- **Images built on the volume (W1b).** The volume is kept for an overlay in a
  pool, also in one that only libvirt lists yet, and for a VM whose XML names
  the volume behind its disk, by path or by pool and volume: only while it runs,
  or in its stored XML.
- **The next start (W1b).** The volume is kept when a running VM has it only in
  its stored definition: as a disk, by pool and volume, or behind its disk.
- **Lists (W1b).** The suite caches the lists of the fixture, so all these VMs,
  pools and overlays are missing in the lists that the connection has: they
  stand for what another program made a moment ago. The other way round, a VM, a
  pool or an overlay that only these lists have keeps the volume too. When both
  have a pool, the folder that libvirt has now counts.
- **Defined during the search (W1b).** Another program defines a VM with the
  volume right before libvirt lists the pools, the volumes of a pool, or the
  VMs. The volume is kept, whether that VM has a name of its own or the name of
  the deleted VM.
- **No answer (W1b).** Each libvirt call after the undefine fails once, in turn,
  among them all that list or read the VMs, pools and volumes: the volume is
  still there, with one notice. The same for an exception that is no
  libvirtError, and for one volume that libvirt lists but does not find: a file
  that was deleted by hand, or an overlay whose file is away.
- **The deleted VM is still listed (W1b).** Its own name does not keep the
  volume. A name that contains it, is contained in it or differs in case does,
  and so does an overlay on the volume.
- **The plain case (W1b).** The volume is deleted, and nothing else changes,
  although another VM has disks with similar names, the same volume name in
  other pools, and the metadata of Unraid.
- **Key mismatch.** The volume is kept, with a notice. The same when the path of
  the record is another file than its pool, name and key (W1b).
- **The VM's disk points elsewhere (T-15).** `created_volume` matches the
  volume key, but the parsed disk source is another path. The volume is kept,
  with a notice.
- **Delete fails.** A notice is returned, and the VM is gone.
- **Start-over rule (SAF-07).** `discard_vm` raises `ActionError` before any
  undefine, and keeps the created volume, for a record that has
  `windows-installed` or a later answer, for a finalised XML and for an
  adopted record, with `delete_volume` False and with True. With a shown
  record that allowed it, `discard_vm` raises when the stored record changed
  since: `windows-installed` ticked, adopted, invalid, missing, another VM's
  record, or too new. `discard_vm(conn, dom, None)` deletes only when the
  stored record is none or allows Start Over, and raises for every other
  stored record.
- **User storage.** User-chosen storage is never deleted.
- **What stays (gui-11, gui-12).** The notices name the VM and each disk image that
  is left, once, and not the ISOs, other devices or the volume that was deleted.
  The undo commands of the record are in the result, also when the VM was started
  meanwhile, and not while the VM is still defined.

**Finalisation:**
- **Plan on the install build.**
  - LG mode: exactly three changes (remove sda, remove sdb, video none).
  - Direct mode: exactly two changes, with no `CHANGE_VIDEO_NONE` in any
    direct-mode plan (SAF-04), and the direct notice present.
- **Planner edge cases:**
  - a changed cdrom source is kept with a notice;
  - an ejected drive is removed;
  - an already removed drive is ignored;
  - a user's extra cdrom sdc is untouched;
  - video qxl, or two videos, gives a notice;
  - nothing outside `<devices>` changes (compare the XML with `<devices>`
    removed).
- **Apply on a shut-off VM.**
  - The UUID, MAC, marker and record are kept.
  - **Invariant (T-03):** `device_keys(after)` equals
    `device_keys(build_guest(fresh_conn, final_options(options)))`, where
    `fresh_conn = utils.URIs.openconn(uri)`. That build is **not** defined,
    because `device_keys` ignores what libvirt adds at define. This is tested
    in both display modes.
  - A second run is a no-op with no define (a counting wrapper around
    `conn.defineXML`).
- **Refusals.** A running VM is refused, and the XML is unchanged. The XML is
  changed between the read and the define: the action aborts without a
  define (SAF-12). `isActive` returns 0 and then 1: the action is refused and
  `defineXML` is not called (T-14 e).
- **Post-check tampers (T-05).** The real `_verify_finalized` is kept. Eight
  cases:
  1. A `defineXML` wrapper removes `<bluevm:vm>` before defining.
  2. It removes the provisioning element.
  3. It changes the sound model.
  4. `provisioning.apply_plan` is monkeypatched to skip the video change, so
     the keys are equal but the plan is not empty.
  5. A domain wrapper's post-define `XMLDesc` reports another UUID.

     Cases 1 to 5 each give a rollback and an `ActionError`, the same
     `XMLDesc(INACTIVE|SECURE)` as before, and no finalize step in the
     record.
  6. The rollback define fails as well. The `ActionError` names `virsh edit`
     with the URI of the connection, a local and a remote one, and no second
     exception escapes. The same for `restore_setup_display`.
  7. The define itself fails. There is no rollback define (counting
     wrapper), and the `ActionError` carries the libvirt text.
  8. After the define, a `libvirtError` from `metadata()` or `XMLDesc()`,
     and `XMLDesc` text that is not XML, each give an `ActionError`, two
     defines and the original XML.
- **Record update fails after the define (T-14 c).** The define is kept,
  `FinalizationResult.notices` is set, and finalize is derived done.
- **SECURE (T-06).**
  1. Define the test VM, then redefine it with `passwd='s3cret'` on its
     `<graphics type='spice'>`.
  2. Run `apply_finalization`, `restore_setup_display`, and a forced
     post-check rollback (tamper case 3).
  3. After each, `'s3cret'` is in `dom.XMLDesc(INACTIVE|SECURE)`.
  4. With caplog at DEBUG level, the password appears in no log record.
- **Restore display.**
  - `restore_setup_display` gives the video back and makes finalize the
    current stage again.
  - Tamper cases 1 and 3 roll back (T-14 d).
  - An adopted final XML gets `vga` (SAF-17).
  - A record without a setup display, created or adopted, gets `vga` stored
    before the define. When that write fails, nothing changes. When the
    write after the define fails, the record still names the display. A
    stale record that names the display while the stored one does not gets
    it stored after the define. In each case the plan then holds
    video-none, Restore is hidden, and finalising again switches the
    display off.
- **Compare files.** `wizard-install.xml`, `wizard-final.xml` and
  `wizard-final-direct.xml` match under both backends. All three XMLs pass
  `FORBIDDEN_XPATHS` and `FORBIDDEN_TEXT`.

**Adopt and listing:**
- `adopt_record` on an install XML without a record finds the media and the
  setup video. On a final XML it finds none.
- Neither `adopt_record` nor `new_record` writes a security entry, although
  the XML has a TPM and a secure loader (T-20).
- `reset_record` works on `win11-mismatch` (runtime copy) and on
  `win11-norecord`. It refuses a valid record and a too-new one.
- `list_setup_vms` lists `win11-recorded` (ok), `win11-norecord` (none),
  `win11-badrecord` (invalid), `win11-futurerecord` (too-new),
  `win11-mismatch` (mismatch) and `win11-newer` (read-only). It does not list
  `plain-vm`, `busy-vm` or `clone-vm`. It lists a runtime clone with an
  explicit `guest.uuid` and a copied record as `mismatch`.

**Resume (T-11):**
- **Same connection.** Create a record and write steps. Drop all objects, look
  the domain up again by UUID, read the record and evaluate: the stage is the
  same. The same check is run while the VM runs.
- **Restart variant.** A second connection on the same URI evaluates the
  static `win11-recorded` and gets stage drivers.
- **Fail and resume, per stage** (parametrised): a failed first start, a
  failed record write after a start, a failed finalise define, a failed
  finalise post-check, and a failed restore. Each time, a fresh read
  evaluates to the same current stage with the action still enabled.

**Confirmations.**
- Each confirmation contains its effect, recovery and rollback phrases, with
  the named values filled in.
- The recovery command contains the name, or the UUID for a name that `virsh` or a
  shell could read in another way: one that starts with a digit or a sign, has
  other characters, or has the form of a UUID (SAF-11, gui-6).
- A VM name with a space is still rendered safely: the name appears only in
  quoted prose.

**No side effects (T-13).** `state_snapshot` is equal before and after each
of these:
- `evaluate`;
- `readiness_items`;
- `evaluate_start_gate`;
- `list_setup_vms`;
- `read_record`;
- every refused action.

`offline` stays inactive and `isolated` stays inactive.

### 6.5 `tests/test_bluevm_wizard.py` (W2)

**Host facts:**
- **Main URI.** Every NVIDIA GPU is listed. 01:00.0 is ready, and 04:00.0 is
  not, with a reason.
- **FakeHostTree.**
  - The drivers and classes come from sysfs.
  - boot_vga has three cases (T-20): `boot_vga=1` on 01:00.0 makes the GPU not
    ready; a missing `boot_vga` file gives False; a missing device directory
    gives None.
  - Host memory comes from meminfo.
- **USB controller (S7R-02).** A GPU with a USB controller on a host driver, on
  `pci-stub` or on none is not ready, with the text of section 3.9, also when
  the boot display and the IOMMU are reasons too. With the controller on
  vfio-pci, or with an unknown driver, it is no reason, and the serial bus
  controller of such a card never is. The GPU of the reference host, which has
  a display and an audio function only, is ready with every driver.
- **Without HostFS.** Host memory comes from nodeinfo: the test driver
  reports 31,796 MiB for `<memory>32559108</memory>`, so the result is
  32,559,104 KiB ([V]).
- **Topology (T-12).** The `topology` argument is used.
- **Other VMs with the card (gui-18).** VMs that have it, get it or lose it at
  their next start, or have only its audio function. A VM whose XML cannot be
  read is left out.
- **Pools and networks.** The pools are listed with `default` first.
  `offline` is not listed and stays inactive (T-13). Both networks are
  listed with their state.
- **Refresh of the pools (POOL-1).** The test driver takes a refresh and changes
  nothing, so stand-ins let `info()` give what the last refresh found. They ask
  the driver first: a refresh that it refuses finds nothing (POOL-N2).
  - The facts have the free space of now after `refresh_pools()`, and not
    before, on the main and the remote URI.
  - Each active pool of the types `dir` and `fs` is refreshed once. `offline`,
    `blockpool` and a pool of the type `netfs` are not.
  - Three errors of libvirt, each in each of the three pools: this pool keeps its
    old number, the others get the new one, and the log has the reason. No error
    leaves the function, also not when libvirt has no list of pools. The log has
    the reason then too.
- **Connection gate.**
  - The session URI sets `conn_problem`.
  - The non-QEMU URI sets the "Connect to qemu:///system" text (T-20).
  - The remote URI passes, with `is_remote` set.
  - With a recording HostFS on the remote URI, nothing is read (T-10).

**Choices:**
- **Names.**
  - `suggest_vm_name` gives `win11-nvidia` on the fixture, and
    `win11-nvidia-2` after defining `win11-nvidia` at runtime.
  - `VM_NAME_RE` refuses `"win 11; x"` and `"a/b"`, and accepts
    `win11_nvidia-2.test` (SAF-11).
  - "." and "..", and a name above the limit, are refused for the VM and for
    the volume. The longest names pass Create with its record.
- **Volume names.** `suggest_volume_name` skips existing volumes. It never
  calls `refresh()` (counting wrapper), and never constructs a
  `StorageVolume` (`StorageVolume.__init__` monkeypatched to fail; T-13).
- **Disk size (SAF-05).** `suggest_disk_gib` gives 100 on `default` (120 − 20)
  and 64 on `small`.
- **`cpu_options`.**
  - On amd-6c12t-apu it gives only default (recommended, 10 vCPUs).
  - On intel-hybrid it gives hybrid and default.
  - On a multi-L3 fixture it gives l3 and default.
  - A forced invalid strategy is never offered.
- **`memory_plan`.** Default, balanced and custom work. Custom 30 GiB on 31
  GiB raises ValueError. The warnings pass through.
- **The start hook (gui-2).** For a MemTotal from 8 to 64 GiB in steps of 64 MiB,
  each display and several numbers of vCPUs: `qemuhook.capacity()` takes
  `max_memory_gib()`, and refuses 1 GiB more. It gets the overhead that
  `qemuhook.parse_domain()` reads from the XML that libvirt has of the defined
  VM. `tests/test_bluevm_plan.py` compares `plan_memory()` and the hook too,
  with both page sizes.

**`check_page`.** Each row of the table in section 3.4, positive and
negative:
- **Paths.**
  - The remote URI with a local path.
  - The same path twice, also via `..` in one of them.
  - A directory as an ISO (a tmp dir).
- **The content of the ISO files (gui-17).** Small images with the header of a
  real one:
  - each volume name of section 3.5 in each of the two fields, and both files in
    each other's field;
  - a text, an empty file, a download that stopped, one byte too few, and data
    after the image;
  - no more than 40 KiB are read, and a file that cannot be read is no problem;
  - an image with blocks of 1024 bytes;
  - a file that is a volume of a pool, as after virt-manager made a pool of the
    folder of an ISO. A volume that is a FIFO is not opened.
- **Storage safety (SAF-01).**
  - A block device as the disk and as an ISO, through the
    `stat.S_ISBLK = stat.S_ISREG` monkeypatch of the profile tests on a tmp
    file.
  - A path under `/dev/`, given as a tmp symlink whose realpath is
    monkeypatched.
  - The `blockpool` volume `/dev/bluevm-vg/winpart`.
  - A pool volume of type dir.
- **Names.** A name in use, and a name with invalid characters.
- **Growth (SAF-05).** On `small` with 64 GiB: an error without
  `disk_growth_ack`, and a warning with it. The free space of now counts, not
  that of the facts.
- **Planned path.** `used.qcow2` was deleted, but `plain-vm` still names it: an
  error on `volume_name`, also when libvirt lists the VM only after the
  preview (Create refuses). A libvirt error is not a pass.
- **Existing disks (SAF-08).**
  - `used.qcow2` (shut-off `plain-vm`): an error naming `plain-vm` without
    `disk_shared_ack`, and a warning with it.
  - `busy.qcow2` (running `busy-vm`): an error even with the tick.
  - `base.qcow2` (backing file of `overlay.qcow2`): an error.
  - `existing.qcow2`: only the "can erase everything" warning.
  - The same results for other names of the file: a link, a link of its own for
    each of two VMs, extra slashes in the chosen path or in the XML of the VM
    (also remote), a disk by pool and volume, and an argument for QEMU. A file
    behind the disk of a running VM is a backing file, also when the XML names
    it by pool and volume.
  - A VM with the metadata of Unraid blocks neither the page nor Create, with
    both XML backends.
- **Size and pool.** A size below 64 GiB gives a warning. A pool UUID that
  differs from `choices.pool_uuid` gives an error. A pool that got another
  folder since the facts gives the new disk a path in that folder.

**Access:**
- A stub checker returns fixlists, and `find_access_problems` maps them.
- On the remote URI the checker is never called.
- `fix_access` passes exactly the given dirs and user to the stub fixer, as
  keyword-only arguments. It drops `ignored_dirs` itself and reports them in
  `skipped`. It returns the fixer's errors (T-10).

**`build_preview`:**
- **Checker forwarding (T-09).** It forwards its checker: the stub records
  exactly the Windows ISO, the virtio ISO, and the disk path or the planned
  volume path.
- **Reference choices.**
  - Warnings come in order and are deduplicated.
  - The difference texts equal `describe_finalization` on the same build.
  - The planned volume line and `disk_text` are present.
- **Readiness (SAF-09).** With nouveau on 01:00.0 in a FakeHostTree:
  - readiness has the `start-gpu-driver` ERROR with the hand-off text;
  - `can_create` stays True;
  - the "cannot start until" sentence is present.
- **Huge pages.** A `hook` OK result turns the huge page shortfall into INFO.
- **Other VMs with the card (gui-18).** The notes follow the line about the GPU.
  They are no problem and no warning.
- **Unguarded starts (SAF-03).** `unguarded_start` is True for the managed
  build, and False with a `hook` OK result.
- **Hand-off text (section 3.9).** A result `gpu-binding:0000:01:00.0` with
  advice switches the hand-off text to the "Host Check shows how" variant.
- **Failing build (T-21).** A missing virtio ISO gives one summary problem
  that carries the profile message.
- **Unenforced ticks (W-D20).** A choices object with the SAF-05 or SAF-08
  conditions but without the ticks gives problems, whatever GTK did.
- **Storage after the build (SAF-01).** `guest_storage_problems` catches a
  block disk that the page check missed. The test monkeypatches the page
  check to return nothing and uses the `blockpool` volume.

**`create_vm`:**
- **New volume.**
  - The volume is created in `default` with format qcow2.
  - The domain is defined with the marker. Its record holds the media targets
    sda and sdb, `setup-video="vga"`, the created volume key and the
    `access-fix` entries passed in.
  - The VM is not started.
- **Existing disk.** No volume is created, and the record has no
  `created-volume`.
- **Failures (T-08, SAF-06).** Each case runs with a new volume and with
  DISK_EXISTING where it applies.

  | Case | Expected |
  |---|---|
  | (a) define fails | New: the volume is deleted and nothing remains. Existing: `existing.qcow2` is still in `default`, and nothing is defined. |
  | (b) `write_record` fails | The VM is undefined. A new volume is deleted only when the VM is gone; `existing.qcow2` is always kept. |
  | (c) a `defineXML` wrapper strips the marker | Step 6 raises, and `discard_vm` refuses. `CreateError.leftovers` names the VM. The created volume is **kept** and named, because the VM still refers to it (SAF-06 takes precedence over T-08 c; section 13). |
  | (d) `vol_install.install` raises | Nothing is defined, the volume list is unchanged, and there are no leftovers. |
  | (e) every undefine fails during the rollback | The leftovers say "still defined", and the volume is kept. |
  | (f) a preview with problems | `CreateError` before any write; `state_snapshot` is unchanged. |
  | (g) a wrapper starts the VM during the rollback's undefine | The volume is kept, and the leftovers name both. |
  | (h) the volume delete fails | The leftovers name the path. |

- **Drift.** `build_guest` is monkeypatched to add a warning. The result is a
  `CreateError` and a full rollback.
- **Storage at Create (SAF-01).** A preview for the `blockpool` volume is
  made while `wizard.storage_problems` and `wizard.guest_storage_problems`
  are monkeypatched to return nothing. Both are then restored, and
  `create_vm` refuses at step 4.3 before any domain exists. No volume is
  created, because the disk is DISK_EXISTING. The mutant "drop the
  create-time storage check" fails this test.
- **Races.**
  - The pool is stopped between preview and create: refused before
    `build_vol_install`. The pool stays inactive (T-13) and is restored
    afterwards.
  - The pool is redefined with another UUID: refused (SAF-24).
  - The pool is redefined with another folder and the same UUID: refused before
    `build_vol_install`. The next preview has the new path, and Create takes it
    (W1b).
  - The volume name is taken: `validate()` raises, and nothing is defined
    (T-15).
  - `busy-vm` is "started" between preview and create, through a
    monkeypatched `disk_users`: refused (SAF-08).
  - Another program defines a VM with the existing disk or the planned path,
    shut off or running, or builds an image on it: refused on the main and the
    remote URI, with both XML backends. The lists of the connection do not show
    it yet (W1b).
- **No answer (W1b).** `listAllDomains`, `listAllStoragePools` or
  `listAllVolumes` fails, libvirt does not find a volume that it lists, or the
  search has a bug: refused with the text of section 3.10, for a new and for an
  existing disk. Nothing was created, and the same preview works as soon as
  libvirt answers. A volume whose file is gone stops Create only until
  `refresh_pools()` (POOL-1).

**No side effects (T-13).** `state_snapshot` is equal before and after each
of these:
- `gather_host_facts`;
- every `check_page` page;
- `build_preview`;
- a refused `create_vm`.

None of them refreshes a pool. After `refresh_pools()` the snapshot is equal
too.

**Mutation guard (T-13).** A test patches `StorageVolume.pool`'s setter to
fail. That catches the mutant "check_page builds a StorageVolume on the
selected pool".

### 6.6 GTK tests

**W3, `tests/bluevm_gtkstub.py`.**
- **The move.** These names move out of `tests/test_bluevm_ui.py`, unchanged
  in behaviour:
  - `_FakeObject`, `_FakeIconTheme`, `_FakeClass`, `_FakeGtk`,
    `_FakeBuilder`, `_FakeGObjectUI`;
  - `_on_fake_base`, `_run_thread`, `_run_idle`, `_emit`, `_count`;
  - `_FakeConn`, `_FakeEngine`, `_FakeErr`, `_FakeManager`,
    `_FakeConnManager`;
  - the property, signal and class helpers.

  Public names drop the leading underscore. `tests/test_bluevm_ui.py` keeps
  the underscore names as aliases (`_FakeGObjectUI = gtkstub.FakeGObjectUI`
  and so on), so Phase 4 S10's text stays valid (T-17).
- **GTK 3.24.52 facts the stand-ins follow** (W3 and its fix rounds, Xvfb
  probes; model a new case with such a probe before a stand-in uses it):
  - `gtk_widget_destroy()`: the widget leaves its container and is hidden,
    then its own "destroy" handlers run. Then the RUN_CLEANUP class handler
    runs: a radio leaves its group (group-changed goes to the remaining
    single member first, then to itself), a menu item destroys its submenu,
    a menu detaches from its item, a container destroys its children in
    order. Then all handlers are disconnected; a nested `destroy()` is a
    no-op.
  - Notebook destruction: each page is unlinked without a switch-page. When
    the current page leaves, no page becomes current (`get_current_page()`
    is -1); while another page is current, it stays current. Then the page's
    tab label is destroyed, then page-removed(page, its old index), then the
    page's destroy.
  - `ListBox.remove()` of the selected row emits row-selected(None) and
    selected-rows-changed, except while the list is in destruction. Builder
    tab labels have the notebook as parent; row headers set with
    `set_header()` are not parented and are cleared on remove.
  - Emission: a handler disconnected during an emission does not run in it,
    also when `destroy()` of the widget or of a container disconnects it. A
    handler connected during an emission runs from the next one.
  - Label widgets of GtkFrame and GtkExpander (`<child type="label">`,
    `set_label_widget()`, `set_label()` or the label property) have the
    container as parent; `get_children()` and `show_all()` put them after
    the child; `destroy()` destroys them after the children; `remove()`
    unparents without destroying. `set_label()` makes a new shown Gtk.Label;
    a frame's label has neither markup nor mnemonics, an expander's follows
    its use-markup and use-underline. The MenuItem submenu property attaches
    like `set_submenu()`.
  - The focus of a window is gone at once when its widget, or a container of
    it, becomes insensitive, is hidden, is removed or is destroyed (W5). It
    does not come back by itself. A window that hides keeps its focus.
  - `Gtk.ComboBoxText.get_cells()` gives its one cell renderer, and none after
    `destroy()` (W5).
- **Stand-in refusals W4 and W5 may hit.** NotImplementedError for any other
  `.ui` child type or internal child (only `internal-child="selection"` of a
  GtkTreeView is allowed), tab-label visibility, Notebook `set_tab_label*`,
  `set_action_widget` and `set_menu_label*`, a non-Scrollable widget in a
  ScrolledWindow, `get_children()` of buttons, menu items and the classes
  made with children, `add()`/`pack_start()`/`insert()` into ComboBox,
  Dialog, FlowBox, ActionBar, SearchBar, TreeView and the other containers of
  `_ADDS_ELSEWHERE`, `Gtk.Menu.get_parent()`, and the widget-tree properties.
  AssertionError where GTK only warns: a second child of a Bin, a third child
  of a Paned, a wrong-class child of a menu, a tool bar or a tool palette,
  and a label widget that already has a parent. Read stand-in bookkeeping
  only through `gtkstub.rec(obj)` (conn, connmanager, engine, err, browser,
  window class), never as attributes; `FakeAsyncJob` runs through
  `run_job()`, and `connect_opt_out()` returns a handle.
- **Environment (T-16 item 1).** `_import_ui_modules` moves into the stub
  module as `import_ui_modules(*names)`. It sanitises `DISPLAY`,
  `WAYLAND_DISPLAY`, `GDK_BACKEND` and `NO_AT_BRIDGE` before Gtk is imported.
  Every GTK test file imports Gtk and virtManager **only** through it. pytest
  imports `test_bluevm_setup_ui.py` before `test_bluevm_ui.py`, so no file may
  rely on another having run first.
- **New GTK behaviours.** Each one is added only where the real GTK class has
  the method. The extended self-test `test_bluevm_ui_stand_ins` checks each
  one:
  - GtkEntry: `get_text`, `set_text`;
  - GtkToggleButton, GtkCheckButton and GtkRadioButton: `get_active`, and
    `set_active` emitting "toggled";
  - GtkComboBoxText: `append`, `remove_all`, `get_active_id`, and
    `set_active_id` emitting "changed";
  - GtkSpinButton: `set_range`, `get_value_as_int`, and `set_value`
    emitting "value-changed";
  - GtkNotebook: `set_current_page`, `get_current_page`;
  - GtkListBox: `remove`, `select_row`, `get_selected_row`;
  - GtkLabel: `get_text`;
  - GtkExpander: `set_expanded`.
- **virt-manager stand-ins (T-16 items 2-4).**
  - **`FakeErr`** gains `ok_cancel`, `yes_no`, `warn_chkbox`, `err_chkbox`,
    `show_info` and `show_err`. They return scripted answers and record their
    arguments. `warn_chkbox` and `err_chkbox` return `[response, checked]`
    and have no title parameter. Every method is bound to the real
    `vmmErrorDialog` signature through `_bind`.
  - **`FakeConfig`** has `get_perms_fix_ignore` and `add_perms_fix_ignore`,
    bound to the `vmmConfig` signatures. It is injected through the stand-in
    base's `config` property, because a real `vmmConfig` cannot be created in
    tests.
  - **`FakeDomain`** has `get_uuid`, `get_name`, `get_backend`, `is_shutoff`,
    `is_active`, `connect`, `disconnect_by_obj` and `emit`.
  - **`FakeConn`** gains `list_vms`, `get_vm`, `schedule_priority_tick`, the
    "vm-added" and "vm-removed" signals, and `is_active`.

  The names of `FakeDomain` and `FakeConn` are checked against `vmmDomain`
  and `vmmConnection` with `inspect.signature`. Those modules import fine
  without a display.
- **Async job stand-ins (T-02).**
  - **`FakeAsyncJob`** runs the callback through the **real**
    `asyncjob.cb_wrapper`, then calls `finish_cb(error, details,
    *finish_args)`.
  - **The `simple_async_noshow` stand-in** routes through the **real**
    `asyncjob._simple_async_done_cb`, so the unconditional `finish_cb()`
    after an error is exercised.
- **Other stand-ins (T-01).**
  - `FakeStorageBrowser` records its calls.
  - `FakeVMWindow` records `get_instance` and `show`. It is installed with
    `monkeypatch.setitem(sys.modules, "virtManager.vmwindow", fake_module)`
    before the handler runs. There is **no** `inspect.signature` check
    against the real `vmmVMWindow`, because importing it aborts. If a
    signature check is wanted, it reads `virtManager/vmwindow.py` with `ast`.
- **Worker guard (T-16 item 5).** `run_thread` asserts that every function in
  a registry was replaced by a recorder before it runs a worker. The
  registry covers every libvirt- or host-touching pure function that the GTK
  modules call:
  - from `wizard`: `refresh_pools`, `gather_host_facts`, `check_page`,
    `build_preview`, `create_vm`, `find_access_problems`, `fix_access`,
    `suggest_vm_name`, `suggest_volume_name`;
  - from `hostcheck`: `run_host_checks`;
  - from `provisioning`: `list_setup_vms`, `evaluate_start_gate`,
    `readiness_items`, `start_vm`, `force_off`, `apply_finalization`,
    `restore_setup_display`, `discard_vm`, `update_record`, `reset_record`,
    `read_record`.
- **`tests/conftest.py`.**
  - The name check becomes `_is_bluevm_gtk_test(name)`, which returns
    `name == "test_bluevm_ui.py" or fnmatch(name, "test_bluevm_*_ui.py")`.
  - When `gi.require_version("Gtk", "3.0")` fails, every matching file is left
    uncollected without a skip.
  - The terminal summary prints one line per file, as today.
- **No-display import test.** A new test in `tests/test_bluevm_ui.py`
  (GTK-guarded) imports each `virtManager.bluevm.*` module in a subprocess,
  with `DISPLAY` and `WAYLAND_DISPLAY` removed, and asserts `returncode == 0`.
  It globs the directory, so later modules are covered automatically.

**W4, `tests/test_bluevm_wizard_ui.py`**, using the real `.ui` through
`FakeBuilder`.
- **Init.**
  - The real `vmmBlueVMWizard.__init__` connects every handler named in
    `bluevm-wizard.ui`, and only those.
  - The notebook has the 5 pages, and show-tabs is false.
  - The ATK names of all ids in section 5.3 exist and are not marked
    translatable.
- **Navigation.**
  - On the host page, Forward is disabled until the facts arrive. It stays
    disabled for a session URI or when no GPU is ready.
  - A stale worker result (an older generation) is ignored.
  - A validation error calls `val_err`, and the wizard stays on the page.
  - Back from the summary drops the preview.
  - Cancel with changed choices asks `yes_no`; "No" keeps the window open
    (SAF-24).
  - A name of a button or a tick in a message is the label of that widget.
  - The wheel over a combo box or a number field does not change it.
- **New host facts (POOL-1).**
  - The worker of the host page, of a page with an error and of the summary
    refreshes the pools right before it reads the facts. Nothing in the main loop
    refreshes them, and neither does a page without an error.
  - Two workers never refresh at the same time.
  - When libvirt refuses, the wizard goes on to Create with the old number.
  - After an error that nobody expected, Try Again refreshes the pools and does
    not wait for the worker before it (POOL-N2).
  - An error that holds only for the old facts keeps nobody on the page. What it
    said about other VMs with the disk image is gone too.
- **Resources.** The memory radios and the custom spin feed
  `WizardChoices`. The CPU combo lists only `cpu_options`. The warnings are
  shown before Forward.
- **Media.**
  - "Browse..." of an ISO field opens the file chooser, which starts in the right
    folder, remembers it and fills its own field (gui-8). A folder that the user
    cannot read counts for nothing. Cancel changes nothing, and neither does a
    file that the user chooses after the connection was lost or removed.
  - The buttons for the storage pools, and "Browse..." on a remote connection,
    open the storage browser with the right reason.
  - A dir pool is offered and the logical pool is not.
  - The growth tick appears only when the size exceeds the room, and its
    value reaches `WizardChoices.disk_growth_ack`.
  - The shared tick appears only with other users, and its value reaches
    `disk_shared_ack`.
  - Every warning of `check_page` about a new disk shows before Forward, and
    only once after Back.
  - When the user makes room for the disk, the next Forward counts it, and so do
    Check Again and the wizard when it is opened again. The error and the page
    have the same number (POOL-1).
  - The warning about another ISO in the virtio-win field shows as soon as the
    file chooser or the storage browser has filled the field. After a typed path
    Forward stays once and says why. Another path in the field takes the warning
    away, and one in the other field does not (guiw-c1).
- **GPU and display.**
  - Only ready GPUs get a radio, and the function rows show the drivers.
  - "row-activated" chooses the GPU of the row. A GPU that is gone when the
    summary is made leaves none chosen.
  - `gpu-readiness` shows the hand-off text when the display function is on
    nouveau, and the notes about other VMs with the card (gui-18).
  - The LG prerequisites label and the honest direct-mode note are present.
- **Summary.**
  - The preview stub's texts land in the labels and list boxes, including
    "Before the first start" and the SAF-03 text.
  - Create is insensitive while there are problems. One of them is a disk whose
    room is gone since the page about it (POOL-1).
  - Fix Permissions shows the confirmation. On No, the fixer stub is not
    called. On Yes, `fix_access` gets `ignored_dirs` from `FakeConfig`.
    Ticking "don't ask" calls `add_perms_fix_ignore`, and the warning
    stays. The folders of every run reach `create_vm(access_fixes=...)`.
  - Cancel has the first focus in each confirmation.
- **Create.**
  - Cancel in the confirmation does nothing.
  - On OK, `create_vm` runs in `FakeAsyncJob`. On success the wizard hides
    and `on_created(uuid)` runs.
  - On `CreateError`, `show_err` receives every leftover line in its details,
    and no "Traceback" (T-02).
  - When a file of a pool was deleted by hand after the summary, Create refuses,
    and the next click makes the VM (POOL-N3).
  - An unexpected exception shows upstream's traceback in the details.
  - virt-manager refreshes the pool of a new disk once, after Create and also
    after a failed one, and none for an existing disk (gui-20). With the real
    pool object of virt-manager, the lookup of the Delete dialog finds the new
    volume only then.

**W5, `tests/test_bluevm_setup_ui.py`**, plus the pinned updates in
`tests/test_bluevm_ui.py`.
- **The VMs.** Each test defines its VMs on a fresh test-driver connection, and
  the tab reads them there with the real functions of `provisioning.py`. The
  functions that start or change a VM are stubs. They write the effect of the
  real function to that connection, so that the tab can read it back. The tab
  itself writes nothing.
- **VM list.** The combo has the blueVM VMs of the connection. With no VMs,
  the empty label shows. With `select_vm(uuid)`, the selection is right. The
  list ellipsizes a long name, and the tooltip has all of it.
- **Stages and steps.** The stage rows come from a real `evaluate()`. While the
  VM runs, they follow its stored XML.
- **Interaction.**
  - A step toggle calls the `update_record` stub with the right step.
  - A failing `update_record` stub is called exactly once, and the toggle
    ends inactive (T-16 item 7). Try Again stores the answer.
  - The report and result combos write their values, and "Not answered yet"
    takes an answer back. The wheel over them changes nothing.
  - Afterwards the answer has the focus again. After an action a button has it,
    never an answer. Tab leaves the list of stages.
- **Actions.**
  - Labels, visibility, sensitivity and tooltips follow `SetupView`.
  - The start gate gets the Host Check results and the record, for the tab and
    for a start.
  - A blocking gate gives `val_err` and no start. `setup-blocking` lists the
    items with their advice, already before the click.
  - With warnings, the confirmation appears. Cancel does not start, and the tab
    is read again. OK calls the `start_vm` stub with `shown_gate` and
    `acknowledged`, asks for a poll, then the `FakeVMWindow` show.
  - A failed start (the stub raises `ActionError`) shows `show_err` with
    `ActionError.details`, and **never** a `FakeVMWindow` (T-02). When the hook
    refused it, the dialog and `setup-error` show only what the hook says (gui-3).
  - A start without an emulated display opens no console, and Open Console asks
    first (gui-13).
  - Fix Permissions asks, opens the folders, stores them and checks again. A
    folder that stays closed, a record that cannot be stored and one that is
    missing each have their own message (gui-10). A VM that the page cannot start
    has no such button, so the focus after an action never goes to it.
  - `GateChanged` leads to a new check and a second question about the VM and
    the host as they are then. When the start is blocked by then, there is no
    question.
  - On the remote URI the checkbox is required: OK without the tick does not
    start.
  - Finalise, restore, force off, reset and start over each confirm first.
    Finalise, restore and start over get the very record of the confirmation,
    and a start reads it again. Start over passes `delete_volume` from the
    checkbox, and the checkbox appears only with a created volume. virt-manager
    refreshes the pool only when the volume was deleted (gui-20). The notice has
    the name of the deleted VM, and the commands that undo Fix Permissions in one
    piece (gui-11, gui-12).
  - A job that outlives a lost connection shows its own result. It does not end
    the next action or an answer that is being stored.
  - The connection or the VM goes away while a question is open: OK does
    nothing. When the connection is back by then, the answer counts.
  - Text from the record and libvirt containing `<b>&` is shown literally
    (SAF-13).
- **Banner and hints.** The banner shows when `SetupView.banner` is set. The
  display hint, the last error and the folder-permission expander show their
  texts. The error of a start is hidden while the VM runs and back after its stop,
  with a text about this page only (gui-19).
- **Signals (T-16 item 6).**
  - "state-changed" on the selected VM re-evaluates the tab.
  - Select A, then select B, then emit A's "state-changed": nothing is
    re-evaluated.
  - "vm-added" and "vm-removed" refresh the list. A signal during an action
    waits for its end.
- **Names.** Every button and menu path that a text names has that label in the
  `.ui` files.
- **Pinned tests** in `test_bluevm_ui.py`:
  - `test_bluevm_ui_menu`: three items in order, each with its handler.
  - `test_bluevm_ui_menu_host_check`: unchanged texts for all three, and those
    for a connection that is not active.
  - `test_bluevm_ui_menu_window` and `test_bluevm_ui_menu_new_vm`: what each
    item opens.
  - `test_bluevm_ui_menu_only_conn` and `test_bluevm_ui_menu_selected_vm`: the
    only connection when nothing is selected (gui-1), and the VM that is selected
    in the main window (gui-21).
  - `test_bluevm_ui_window_init`: the notebook has `hostcheck-align` and
    `setup-align`, and the state-changed callbacks include the Setup tab's.
  - `test_bluevm_ui_window_pages`: when each page reads the host again.
  - `test_bluevm_ui_signal_handlers`: also covers the Setup builder.
  - `test_bluevm_ui_files_registered`: the new `.ui` files are present.

### 6.7 Registration and import guards

- **`tests/test_bluevm_registration.py`** (pure; created by W1 or by Phase 4
  S9, whichever lands first; T-17). It reads files only and imports no
  module under test. It checks:
  - every `virtinst/bluevm/*.py` file name appears in the `files()` list of
    `virtinst/bluevm/meson.build`;
  - the same for `virtManager/bluevm/*.py`;
  - every `ui/bluevm-*.ui` appears in `bluevm_ui_files` in `ui/meson.build`;
  - `po/POTFILES` lists every `ui/bluevm-*.ui` with an element marked
    `translatable="yes"`, and every blueVM `.py` file whose AST contains a
    call to the name `_` or `ngettext`, and nothing else of blueVM (the rule
    of section 12.3 of the Phase 4 design; aligned 22 Dec 2026). A substring test
    would match `__init__(`; the AST test does not. Today `hostfs.py` and
    `artifacts.py` contain no such call, so they are not required;
  - each of these blueVM lists is sorted.

  When S9 lands later, it adds its own policy and data assertions to the file.
- **`tests/test_bluevm_diskusers.py`** (pure; W1b) checks that `wizard.py` and
  `provisioning.py` use the one `disk_users()`, and that no other blueVM module
  calls upstream's text-only search (`path_in_use_by`, `paths_in_use_by`,
  `is_conflict_disk`, `get_volmap`). `diskusers.py` itself imports only the
  standard library, libvirt and upstream's virtinst. It also checks that the
  search ends when images lead back to each other, in one list or only in the
  lists of the connection and of libvirt together.
- **`tests/test_bluevm_gtkguard.py`** (pure; W3) checks two things:
  - **The conftest rule.** `_is_bluevm_gtk_test` matches `test_bluevm_ui.py`,
    `test_bluevm_wizard_ui.py` and `test_bluevm_setup_ui.py`. It does not
    match `test_bluevm_wizard.py`, `test_bluevm_provisioning.py` or
    `test_bluevm_gtkguard.py`.
  - **The import ban (T-01).** It parses every `virtManager/bluevm/*.py` with
    `ast` and fails on a module-level `Import` or `ImportFrom` of the banned
    modules of section 5.2. Relative imports are resolved, so
    `from ..vmwindow import X` counts as `virtManager.vmwindow`.
    - It also sees imports in code that a module runs on import: functions,
      named lambdas and class constructors called or applied as decorators
      by name, transitively, and lambdas called or used as decorators. It
      resolves relative `import_module()` and `__import__()` with a level or
      a fromlist, the module name given as `name=`, aliases of
      `import_module` and `__import__` (`from importlib import import_module
      as X`; plain, annotated and walrus bindings), named lambdas bound with
      an annotation or a walrus, and the metaclass of a module-level class.
    - Indirect routes (attribute calls, computed names) stay with
      `test_bluevm_ui_no_display_imports`, which needs GTK.

### 6.8 Mutation checks

Each slice's "done when" includes running these mutants by hand. Each must
make at least one test fail.

- **W1:**
  - drop the marker check in each action;
  - write in the marker namespace;
  - call `set_defaults` in finalise;
  - skip the post-check;
  - delete each post-check condition, one at a time;
  - roll back with non-SECURE XML;
  - read without SECURE;
  - put `CHANGE_VIDEO_NONE` into the direct-mode plan;
  - drop the TPM flag from the full undefine step;
  - always add the NVRAM flag;
  - delete the volume when another VM uses it;
  - drop the gone check;
  - treat a host-driver function outside a GPU slot as a WARNING;
  - skip the fresh gate in `start_vm`;
  - drop the `acknowledged` check;
  - call `local_hostfs` before the remote check;
  - offer start-over after `windows-installed`;
  - bind `RECORD_VERSION` in a default argument.
- **W1b:**
  - ask `DeviceDisk.path_in_use_by()` instead of `disk_users()` in Start Over,
    or search only the lists that the connection has, there or in the last check
    of Create;
  - ignore `is_backing_file`, or an exception of the search;
  - read the VMs before the volumes, or look up the name of the deleted VM only
    before the search;
  - pass over a volume that libvirt lists but does not find;
  - ask `path_in_use_by()` about images that lead back to each other;
  - match the deleted VM's name inside other names;
  - compare the key or the path of the volume only;
  - compare only the text of a path on a local connection, or follow links for a
    remote one;
  - leave out a source of names: VMs, pool volumes, files behind a disk, disks
    by pool and volume, arguments for QEMU.
- **W2:**
  - remove the rollback;
  - delete a volume this run did not create;
  - delete the created volume while the VM still exists;
  - remove the drift check;
  - remove `guest_storage_problems` from `create_vm`;
  - accept block volumes in `storage_problems`;
  - call `refresh()` in the name suggestion;
  - build a `StorageVolume` in `check_page`;
  - drop the checker in `build_preview`;
  - drop `ignored_dirs` filtering;
  - ignore `disk_growth_ack`;
  - ignore `disk_shared_ack`;
  - compare paths only by their text on a remote connection;
  - skip `disk_users()` for the planned path, on the page or in `create_vm`;
  - skip the check of the pool's folder in `create_vm`;
  - check `pool.isActive()` after `build_vol_install`.
- **W3:** match only `test_bluevm_ui.py` in conftest; allow a module-level
  `from ..vmwindow import`.
- **W4/W5:**
  - open the console after a failed start;
  - drop the `disconnect_by_obj` on selection change;
  - drop the `_reverting` flag;
  - pass `acknowledged=True` always.
- **W5:**
  - read the record again for Start Over, Finalize or Restore Setup Display, or
    start with the one of the last refresh;
  - give the start gate no Host Check results, for the tab or for a start;
  - ask the second question about the first check, or for a start that is
    blocked by then;
  - take the result of an earlier job for the one of the next action;
  - show the live XML as the VM's devices;
  - skip the refresh after a cancelled start, or the poll after a start;
  - leave the focus where GTK leaves it after an action.
- **Findings of the rehearsal** (the end of section 13):
  - leave out what QEMU needs in the largest memory size, or the part of it that
    is the emulated display or Looking Glass;
  - take a complete ISO for an incomplete one, mind the case of its volume name,
    refuse one that blueVM cannot read, or read that of a remote host here;
  - skip the content of an ISO that is a volume of a pool, take every block for
    2048 bytes, or open a FIFO;
  - show the warning about an ISO only on the summary, keep it for another path,
    or stay on the page for one that the page shows already;
  - look for the card only in VMs that run, or say of each running VM that it
    uses the card now;
  - show the pool buttons for a remote host, start the file chooser in the
    remembered folder first or in one that the user cannot read, or take a file
    after the connection was lost;
  - do not refresh the pool after Create, or only when it worked, or refresh it
    after Start Over without a deletion.
- **Findings of the rehearsal in the Setup tab** (the end of section 13):
  - take the first of several connections, or pass over the VM that is selected
    in the main window;
  - keep the lines of libvirt after the reason of the hook, or show the whole
    error of a record that an older version wrote;
  - leave out the memory that QEMU needs in the size that the advice names, or
    the pages that are free already; let the memory in use change `signature()`;
  - take a hook that is not there for an unknown one;
  - name the Host Check page after every failed start, or after one that the hook
    refused;
  - use a name in the form of a UUID in the recovery command;
  - look only at the function of the GPU for the name of the card, or say the
    name once for each function;
  - give the start check the long hand-off text of the wizard, or the wizard the
    short one;
  - take a file that is gone for one in a closed folder, do not store the opened
    folders, or name Fix Permissions in the question of Create without that
    button;
  - take a file that the user cannot look at for one that is gone, or a folder that
    the user cannot look at for one that QEMU cannot search, or do not name an ISO
    that was not checked;
  - leave the undo commands out of the notice after Start Over, or say of the
    deleted disk or of an ISO that it was kept;
  - open the console after every start, or read the display of a running VM from
    the stored XML;
  - count the VM itself, or a VM that is off, as one that has the card now, or
    name only one of two VMs that have it;
  - hide the errors of the other actions while the VM runs, leave the error of the
    start in the record, or call the last try on this page the last one of all;
  - keep Fix Permissions for a VM that the page cannot start;
  - leave the connection out of the command after a failed undo, or name the local
    one always.
- **Old numbers of the storage pools** (the end of section 13):
  - leave out the refresh on the host page, after an error or for the summary, or
    read the facts before it;
  - do not check a page with an error again, do that with the old facts, keep what
    the first check said about other VMs, or show the old facts;
  - refresh in the GTK thread, at every Forward, in two workers at a time, or in
    `gather_host_facts()`;
  - refresh an inactive pool or one of the type `netfs`, or leave out the type
    `fs`;
  - refresh with a flag that libvirt refuses, or keep the lock after an error that
    nobody expected;
  - let an error of libvirt stop the wizard or the refresh of the other pools, or
    keep it out of the log.

---

## 7. Slices

All slices can start before Phase 4 exists. They consume Host Check results
by check id, hand off through the Host Check page and the guide, and never
call `pkexec`, `bluevm-host` or hostclient. File ownership is disjoint. The
shared registration files get sorted insertions only (section 2).

| # | Slice | Files (owner) | Depends on | Done when |
|---|---|---|---|---|
| W0 | Unmanaged GPU hostdevs (only with O-W17) | `virtinst/bluevm/profile.py`, `tests/test_bluevm_profile.py`, `tests/data/bluevm/compare/profile-default.xml`, `tests/data/bluevm/compare/profile-install.xml`; own PROGRESS lines | Owner approval of O-W17 (joint with Phase 4), and the profile owner's round-2 hand-over of `profile.py` and `tests/test_bluevm_profile.py` | (1) Every hostdev of every build is `managed='no'`. (2) The regenerated compare files differ only in `managed`. (3) The stored test-driver XML keeps it. (4) The whole blueVM suite passes in WSL. (5) ruff, black and pylint are clean. PROGRESS says "implemented, passes synthetic tests"; the libvirt refusal on the reference host is a hardware item. |
| W1 | Provisioning core (pure) | `virtinst/bluevm/provisioning.py`, `tests/test_bluevm_provisioning.py`, `tests/bluevm_testutil.py`, `tests/data/testdriver/bluevm-wizard.xml`, `tests/data/bluevm/compare/wizard-install.xml`, `wizard-final.xml`, `wizard-final-direct.xml`, `tests/test_bluevm_registration.py` (if it lands before Phase 4 S9); sorted inserts in `virtinst/bluevm/meson.build` and `po/POTFILES`; own PROGRESS lines | W0 when O-W17 is approved before W1 starts; otherwise none (it uses the current public API of profile, plan, detect, hostcheck and hostfs) | (1) The section 6.4 tests pass in WSL through the WSL pytest runner, together with the whole blueVM suite. (2) Every W1 mutant of section 6.8 fails at least one test. (3) ruff, black and pylint are clean on the new files. (4) `meson setup` and install work, and test_dist and the registration test pass. PROGRESS says "implemented, passes synthetic tests". |
| W2 | Creation model (pure) | `virtinst/bluevm/wizard.py`, `tests/test_bluevm_wizard.py`; sorted inserts in `virtinst/bluevm/meson.build` and `po/POTFILES`; own PROGRESS lines | W1 | The same checks for section 6.5 and the W2 mutants |
| W1b | One search for the users of a disk image (added after W2) | `virtinst/bluevm/diskusers.py`, `tests/test_bluevm_diskusers.py`; the helpers moved out of `virtinst/bluevm/wizard.py`, the comparisons in `virtinst/bluevm/provisioning.py`, and their tests; a sorted insert in `virtinst/bluevm/meson.build` | W1, W2 | (1) The W1b tests of sections 6.4, 6.5 and 6.7 pass with both XML backends, together with the whole blueVM suite. (2) The W1b mutants of section 6.8 fail. (3) ruff, black and pylint are clean. |
| W3 | GTK test infrastructure | `tests/bluevm_gtkstub.py`, `tests/conftest.py`, `tests/test_bluevm_ui.py` (the move, the aliases, the no-display import test), `tests/test_bluevm_gtkguard.py` | The round-2 UI agent's final hand-over of `tests/test_bluevm_ui.py`. Runs in parallel with W1 and W2. | (1) All existing UI tests pass, with the same tests plus the new ones. (2) The stand-in self-test covers each new behaviour against the real GTK and virt-manager classes. (3) `test_bluevm_gtkguard.py` passes without GTK. (4) The no-display import test passes. (5) The W3 mutants fail. |
| W4 | Wizard window | `virtManager/bluevm/wizard.py`, `ui/bluevm-wizard.ui`, `tests/test_bluevm_wizard_ui.py`; sorted inserts in `virtManager/bluevm/meson.build`, `ui/meson.build` and `po/POTFILES`; own PROGRESS lines | W2, W3 | (1) The section 6.6 W4 tests pass. (2) test_dist passes (GTK 3.22, untranslated ATK names, xgettext without warnings). (3) `test_bluevm_ui_files_registered`, the registration test and the import guard pass. A manual smoke test on a display (the Fedora session), on a test:/// connection only, is recorded as a manual check, not as hardware verification. |
| W5 | Setup tab and entry points | `virtManager/bluevm/setup.py`, `ui/bluevm-setup.ui`, `virtManager/bluevm/window.py`, `ui/bluevm-window.ui`, `virtManager/bluevm/menu.py`, `tests/test_bluevm_setup_ui.py`, `tests/test_bluevm_ui.py` (pinned tests, hand-over from W3); sorted inserts; own PROGRESS lines | W1, W3, W4. It runs one after the other with Phase 4 S10, in the order the coordinator picks. | (1) The section 6.6 W5 tests and the full suite pass. (2) The menu shows three items. (3) The wizard's `on_created` opens the Setup tab. (4) The W4/W5 mutants fail. |
| W6 | Docs | `docs/PANDUAN-WIZARD.md`, `docs/ARSITEKTUR.md`, `docs/PROGRESS.md` | W1-W5 (and W0 if it landed). The manual commands of "Prepare the GPU for the VM" need a host-safety review first (O-W21). | The guide describes the real UI strings, the recovery paths, and what is user-reported. It also states the v1 limits: image files only; console input in direct mode; start only with blueVM's Start until W0 or Phase 4's hook; and on hosts where a driver binds the card at boot, the VM can be created but not started before `bluevm-host setup-vfio` has run (section 3.9). ARSITEKTUR names the modules, the namespace, the flows, the rollback rules and the deviations of section 8. PROGRESS lists every Windows-side item as "not verified on hardware", and records the unguarded-start gap (SAF-03) until W0 lands or Phase 4's hook is installed. |

**Order.**
1. W0, if O-W17 is approved before W1 starts.
2. W1, then W2, then W4, then W5, then W6.
3. W3 runs in parallel with W1 and W2, after the round-2 UI hand-over.
4. If O-W17 is approved later, W0 runs after W6. It then also takes over
   regenerating the three wizard compare files, and the ARSITEKTUR and
   PANDUAN lines about `managed`, as an explicit hand-over.

**Coordination with Phase 4.**
- **S10, the optional "Fix..." dialog.** It modifies `window.py`,
  `virtManager/bluevm/meson.build`, `ui/meson.build` and
  `tests/test_bluevm_ui.py`, so W5 and S10 run one after the other. W5 never
  touches `virtManager/bluevm/hostcheck.py` (Phase 4 S1/S10). W3's aliases
  keep `_FakeGObjectUI` available to S10.
- **S1, `CheckResult.action`.** It is read with getattr, so W1 to W5 work
  before and after S1.
- **S2 changes `hostfs.py`.** The wizard uses only `local_hostfs`.
- **S9 and the registration test.** Whichever of W1 and S9 lands first creates
  `tests/test_bluevm_registration.py`. S9 then adds its policy and data
  assertions.
- **The hook.** The Phase 4 hook must match the marker by its exact URI
  `urn:bluevm:libvirt:domain:1.0` and element `vm`. It must not match a
  `urn:bluevm:` prefix, because the provisioning namespace shares that
  prefix.
- **Result ids.** `hook` and `gpu-binding:<addr>` are consumed as strings. If
  Phase 4 renames them, the wizard falls back to its generic texts, and
  tests cover both variants.
- **O-W17 is joint with Phase 4.**
  - With `managed='no'`, the D-01 early binding becomes a precondition of
    every start.
  - The hook guard still adds its clearer message.
  - Phase 6, which may give the card back to a host nvidia driver while the
    VM is off, would revisit `managed` in a versioned profile change.
- **Phase 4 S0's `tests/bluevm_fakes.py`** is not used by W1 to W5, which
  keep their own small `FakeHostTree`. That avoids a cross-phase dependency;
  the two can be merged later.

**Hand-over from wave 2a (W0, W1 fixes, W3 fixes; 21 Dec 2026).**
- **For W2 (`wizard.py`).**
  - O-W17 is approved and W0 has landed: every GPU hostdev that
    `build_guest()` writes is `managed='no'`, for every function of the
    card. So `start_paths_unguarded(guest, results)` is False for every new
    build, and `summary-start-warning` and the Create confirmation's "start
    only with blueVM's Start button" text no longer show for new VMs. They
    still apply to VMs created before W0 (`managed='yes'` in their stored
    XML) while Host Check has no `hook` OK result.
  - The D-01 early binding (vfio-pci at boot, Phase 4 `setup-vfio`) is a
    precondition of every start. `readiness_items()` and the preview's
    "Before the first start" (SAF-09) show the blocking ERRORs of the
    section 4.7 table, never warnings, until the binding exists.
  - `gpu_handoff_text` points at Host Check and Phase 4's binding, not at
    libvirt's managed detach.
  - W2 tests set `hostdev.managed` explicitly on parsed guests (both
    variants) and never `.replace()` the profile's default.
  - `discard_vm(conn, dom, None)` deletes only a VM without a stored record
    or with Create's new record, and raises ActionError otherwise. Call it
    only on the domain that this run's define returned. A libvirtError while
    reading the stored record propagates before any change and is reported
    like the other rollback failures.
- **For W4 and W5 (Setup tab).**
  - The SAF-03 banner (`SetupView.banner`) shows only while
    `start_paths_unguarded()` is True, that is for an older `managed='yes'`
    VM without a `hook` OK result. For new VMs libvirt itself refuses Run,
    virsh and autostart while a host driver holds a GPU function.
  - Until both GPU functions are on vfio-pci, `evaluate_start_gate()` has the
    `start-gpu-driver:<addr>` and `start-hostdev:<addr>` ERRORs with the
    hand-off text and `can_start` is False. Show them as blocking with the
    hand-off to Host Check, never offer "start anyway", and remember that
    `start_vm` re-evaluates the gate on every Start.
  - Start Over is hidden after any answer later than `storage-driver` (also
    after unticking `windows-installed`, and after Restore Setup Display) and
    for adopted records, with the Delete tooltip. When `discard_vm` raises
    the stored-record refusal, show its message and refresh the view,
    because the stored record changed after the view was built.
    `start_over_confirmation()` never says that no Windows data is lost
    (RV-4, section 13 SAF-07).
  - Restore Setup Display can raise ActionError "blueVM could not update the
    setup record. Nothing was changed." before any change. After the define,
    `apply_finalization` and `restore_setup_display` raise only ActionError;
    a failed post-check gives "The change did not work as planned. blueVM
    undid it." with the details "blueVM could not check the stored VM:
    <error>". Show the message and the details.
- **For W6 (guide).** Start the new VM the first time with the Start button
  on blueVM's Setup tab. Only that first Start resets the VM's UEFI variables,
  so that variables left by an older VM of the same name are not reused. The
  start is then recorded by itself, without any tick. If the VM
  was started another way first (virt-manager's Run button, virsh or
  autostart), tick the checklist steps that are already done before using
  blueVM's Start; otherwise that Start resets the variables again, and
  Windows boots through the default boot entry, which is expected to work
  but is not yet verified on the reference host.

---

## 8. Deviations from ROADMAP Fase 3 and ARSITEKTUR

1. **The T0 bullet** (an `artifacts.py` inventory of CPUID, hypervisor,
   timing, SMBIOS/ACPI, PCI/USB and security state) is **declined and not
   designed**. `artifacts.py` stays untouched and unused. Its fate is an open
   owner decision recorded in PROGRESS.
2. **The `compatibility.py` "Profil Desktop Hardware" contract** is **not
   designed**. That covers the SMBIOS/ACPI/CPU audit, a hardware preset in
   metadata separate from the RAM preset, and the migration of the marker
   shape. The only versioned state added is the provisioning record.
3. **The bullet on hidden KVM, Hyper-V vendor ID, SMBIOS/ACPI and timing** is
   **declined and not designed**. The install and final XML stay under the
   no-disguise checks (`FORBIDDEN_XPATHS`).
4. **"Final devices hardware-coherent"** and dedicated USB, NVMe or NIC
   passthrough are not in v1. The final device set is:
   - Looking Glass mode: the profile's final build, which is the profile's
     devices minus the install DVDs and the setup VGA;
   - direct mode: the same, but with the VGA kept (W-D17).

   Dedicated passthrough would come after a measured functional gap and an
   owner decision.
5. **There is no builder refactor** into device modules. Finalisation edits
   the parsed defined XML. The install and final snapshots are compared
   through the compare files and the `device_keys` invariant against the
   profile's final build.
6. **The wizard's USB/input step is not in v1.**
   - Looking Glass mode uses SPICE input through the Looking Glass client.
   - Direct mode keeps the emulated display, and the console window is its
     keyboard and mouse path. This is a documented limitation.
   - Audio: Looking Glass uses ich9 with SPICE audio; direct mode uses the
     GPU's HDMI/DP audio function, which is passed through with the GPU.
7. **The page layout is merged:** ISOs with the disk, and the GPU with the
   display. The order (host, resources, media, GPU, summary) follows the
   roadmap.
8. **Create does not start the VM.** The first start is a gated Setup action
   (W-D2).
9. **Security validation is recorded from user reports only.** The test
   driver proves nothing about Windows. "Validasi nesting VBS/HVCI ...
   sebelum uji hardware" becomes a user-reported checklist plus a
   hardware-verification item.
10. **The "reference hardware fixture with real IDs"** uses PCI IDs from the
    PCI ID database. Matching them to `lspci -nn` on the reference host is an
    open [U] item.
11. **Phase 4's DV-15** ("The Phase 3 wizard uses hostclient") does not apply
    to v1. The wizard hands off through Host Check results and the guide. A
    wizard-side fix button is a later slice, if the owner wants one (O-W13).
12. **The wizard has its own PCI start checks** (`start-gpu-driver`,
    `start-hostdev`, `start-boot-vga`), so that it can gate before Phase 4
    exists. Once Phase 4's `gpu-binding:<addr>` exists, both show; the
    duplication is intentional and harmless.
13. **The ROADMAP's "disk" choice is narrowed** (W-D16, O-W18). The disk and
    the ISOs must be image files or file volumes. Host block devices,
    partitions and non-file volumes wait for Phase 4's shared host-storage
    guard.
14. **ARSITEKTUR's start flow changes with O-W17.** Line 91 ("memindahkan GPU
    ke vfio-pci secara otomatis (managed='yes')") and start-flow step 4 would
    change: libvirt no longer detaches the GPU, and the Phase 4 D-01 early
    binding is required before any start.
15. **The Fase 3 "Selesai bila" goal cannot be reached on the reference host
    before Phase 4.** On hosts where a host driver binds the NVIDIA card at
    boot (the reference host today), the VM can be created but not started
    before `bluevm-host setup-vfio` (Phase 4 S5) has run there.
16. **"Migrasi profil" tests cover the provisioning record.** The migration
    framework is tested with a monkeypatched v2. The marker's migration stays
    with the profile owner.
17. **"Laporkan kebutuhan API/libvirt yang tidak tersedia sebagai gap
    eksplisit"** is section 10.

---

## 9. Needs real hardware (reference host and a real Windows 11 guest)

**What a test VM answered on 23 December 2026.** The Windows 11 26H2 ISO of the
reference host ran in a VM of a normal user: QEMU 11.1, the devices of the
install XML, Secure Boot and TPM 2.0, but no graphics card, no libvirt and no
SPICE window. Nobody accepted the licence terms, so it ended at that page.

- Item 1: the keyboard works in Windows Setup through PS/2. QEMU gives the keys
  to the PS/2 keyboard as soon as the firmware has ended.
- Item 2: the prompt stands for three to five seconds, and **only Enter works
  there**. With a virtio keyboard the firmware passes no other character on;
  with PS/2 alone every key works. Missed, the screen says "BdsDxe: No bootable
  option or device was found.", and Force Off and Start bring the prompt back.
- Item 4: the requirement check runs before the licence page and passes, with 5
  GB of memory and four vCPUs. The same VM without its TPM is refused there:
  "The PC must support TPM 2.0."

**What the reference host answered on 23 December 2026.** The owner made a VM with the wizard (packages of commit
`6e12be666`) and installed Windows 11 26H2 in it with `docs/PANDUAN-WIZARD.md`: RTX 3070 Ti, 16 GiB, 10 vCPUs, a disk of
70 GiB, Looking Glass mode, not finalised. The numbers are those of the list below.

- Item 1: answered. Keyboard and mouse worked in Windows Setup and in the first-run pages, in the console window.
- Item 2: answered. The owner missed the prompt once, and the firmware's boot menu came, as the guide says; from there the
  DVD drive and Enter lead back to the prompt.
- Item 3: answered for the console window: it showed the firmware, Windows Setup and the desktop, with a monitor on the
  NVIDIA card. Nobody looked at what that monitor showed meanwhile.
- Item 4: answered for 16 GiB and 10 vCPUs: Setup accepted the VM.
- Item 5: answered: both drivers load from the virtio-win DVD, and the guest tools install.
- Item 6: its first point is answered, in Looking Glass mode before finalisation: Windows Update installed the driver
  32.0.16.1088 by itself while the emulated display was present, and Device Manager shows no warning sign.
- Item 10: does not apply: with `managed='no'` and the early binding libvirt detaches nothing.
- Item 16: answered: the start was refused until "Fix Permissions..." had run, and then QEMU read both ISO files, without an
  SELinux denial.
- Item 18: 7 of 20 cycles, all clean (F9.50 of the Phase 4 platform facts).
- New: Windows ignores the virtual power button at the lock screen (UX-7 in PROGRESS).

The list stays for what is not answered yet. Items 1 to 5 came from a test VM before; the reference host confirms them:

1. Keyboard and mouse in Windows Setup and OOBE before vioinput is loaded:
   - implicit PS/2 on q35 through the SPICE console;
   - pointer usability with no USB tablet.
2. The "Press any key to boot from CD or DVD" prompt with OVMF and the
   disk-first boot order: its timing, and that Force Off and Start recovers
   from missing it.
3. **Which display shows OVMF and Windows Setup** while both the emulated VGA
   and the NVIDIA card are present, with a dummy plug and with a monitor
   (SAF-20). If the console stays black, a functional install-time option is
   a later coordinated profile change (section 12).
4. The Windows 11 requirement check passes with the profile: the TPM 2.0 CRB
   emulator, Secure Boot with enrolled keys, 24 GiB or 16 GiB, and 10 vCPUs.
5. Loading viostor in Setup and NetKVM in OOBE. The contents of the
   virtio-win guest tools.
6. The official NVIDIA driver:
   - it installs while the emulated VGA is present;
   - in Looking Glass mode after finalisation (video none), there is no Code
     43 and the picture is on the GPU output;
   - in direct mode with the VGA kept, Windows has two displays, the NVIDIA
     monitor can be set as the main display, and the driver works.
7. Looking Glass:
   - the host works with a dummy plug or a monitor;
   - the client and host versions match;
   - the shared-memory file permissions and SELinux on Fedora 45;
   - the client connects through the SPICE address and port the Setup tab
     shows;
   - input, clipboard and audio work through the client with video `none`.
8. Direct mode: input through the console window while the picture is on the
   monitor.
9. The exact libvirt/QEMU error texts at the first start, needed for
   actionable messages:
   - missing hugepages;
   - the GPU still on nouveau or nvidia;
   - IOMMU off;
   - an inactive network;
   - an ISO permission denied (DAC or SELinux);
   - with O-W17, the "Unmanaged PCI device ... must be manually detached"
     refusal.
10. GNOME behaviour when libvirt detaches the NVIDIA card at start. This is
    relevant only while `managed='yes'` and the card is not bound early
    (Phase 4 D-01, facts F3.3).
11. BitLocker and TPM behaviour after finalisation and after "Restore Setup
    Display".
12. The swtpm state and NVRAM removal for each undefine-ladder step on Fedora
    45 libvirt 12.6.0, including the refusal of a plain undefine while the
    NVRAM file exists.
13. `createWithFlags(VIR_DOMAIN_START_RESET_NVRAM)` on the first start, and
    whether Windows Setup continues after a second reset (the documented edge
    of section 4.8).
14. The metadata API on the QEMU driver:
    - LIVE|CONFIG writes on a running VM;
    - METADATA_CHANGE events reaching virt-manager;
    - the record surviving virt-manager's own redefines (details page, XML
      editor).
15. The host memory source: nodeGetInfo versus MemTotal with the iGPU UMA
    carve-out.
16. The ACL fix for an ISO in the home directory, and whether SELinux
    relabelling (dynamic_ownership) is enough.
17. VBS/HVCI inside the VM on the AMD host (nested virtualization in KVM).
18. 20 start/stop cycles with GPU reset behaviour (RTX 3070 Ti), host
    stability after each stop, and vfio-pci kept after each stop.
19. A VM paused by ENOSPC on a full host file system: the paused state text,
    and resuming after freeing space (SAF-05, SAF-16).
20. The fixture's PCI IDs against `lspci -nn` on the reference host.
21. An image file that is deleted by hand while its pool is active: what the
    storage driver of libvirt answers for the volume, and that the next summary,
    which refreshes the pool, lets Create go on (section 3.4).
22. The refresh of the pools by the wizard (section 3.3): the free space on the
    media page after Check Again, when a big file was deleted while virt-manager
    runs, and how long the refresh takes.

---

## 10. API and test-driver gaps (explicit, per ROADMAP)

- **No compare-and-swap for metadata.** libvirt has none, so two clients can
  lose one concurrent click (section 4.4).
- **No atomic define plus metadata.** There is a crash window between the
  define and the record write. The Setup tab's "Set Up This VM" handles it.
- **No guest state without an agent.** Windows-side state (Secure Boot, TPM,
  VBS, HVCI, drivers) is not available through libvirt without a guest agent,
  so v1 records user reports (O-W6).
- **Remote hosts.** Over a remote connection, blueVM cannot read the host's
  PCI drivers, boot VGA or disks. The start needs an acknowledgement.
- **Upstream's ACL fixer does not report its method.**
  `diskbackend.set_dirs_searchable` does not say per folder whether it used
  an ACL or chmod, so the undo text lists both.
- **The libvirt 12.0.0 test driver lacks**, each [V]:
  - `detachDeviceFlags`;
  - `getGuestInfo` (code 3);
  - the undefine flags `CHECKPOINTS_METADATA`, `TPM` and `NVRAM` (code 8);
  - `createWithFlags(RESET_NVRAM)` (code 8);
  - the refusal of unmanaged hostdevs that are not on vfio-pci (it starts
    them);
  - host driver handling for hostdevs;
  - `<loader>`/`<nvram>` in the stored XML for `firmware='efi'`;
  - the measuring of a pool at a refresh ([V] libvirt 12.6.0): it takes the call
    and changes nothing.

  Domain wrappers cover these paths in the tests, and section 9 covers them
  on hardware.
- **Runtime test domains are invisible to `fetch_all_domains()`.** That comes
  from the virtinst test cache, so in-use tests use static domains (T-11).
- **QEMU/KVM/OVMF.** No gap that needs a patch was found for the v1 scope.

---

## 11. Owner decisions

| ID | Decision | Proposal |
|---|---|---|
| O-W1 | The provisioning namespace URI and prefix (`urn:bluevm:libvirt:provisioning:1.0`, `bluevmprov`), together with the still provisional marker namespace (Phase 4 O-1) | Accept both before the first release. They cannot change silently later. |
| O-W2 | The default disk size, the host reserve and the warning threshold | The suggested size is min(128 GiB, pool free − 20 GiB), and at least 64 GiB. A size above free − 20 GiB needs the growth tick. A warning appears below 64 GiB. |
| O-W3 | The virtio-win ISO is required in the wizard | Yes |
| O-W4 | Stage order: security before finalisation | Yes. The firmware setup is still reachable through the VGA display. |
| O-W5 | The input path for direct-monitor mode | v1 keeps the emulated VGA, with the console window as the keyboard and mouse path (W-D17). Later: USB controller or device passthrough after the IOMMU and host-use checks (Phase 5). |
| O-W6 | A qemu-guest-agent channel for guest-reported state | Not in v1. Security stays user-reported. |
| O-W7 | An ISO outside the pools on qemu:///system | Offer both the confirmed ACL fix and copying the ISO into a pool (which needs administrator rights) |
| O-W8 | On a failed Create, delete the volume blueVM just made, without asking | Yes, when no VM refers to it any more. This is announced in the Create confirmation. |
| O-W9 | Clone handling (record UUID mismatch) | Refuse writes and offer "Reset Setup Record" |
| O-W10 | No install variant without huge pages, and no 1 GiB pages in the wizard | Yes |
| O-W11 | Wizard entry: the blueVM menu and the Setup tab only, with no `# blueVM:` button in createvm.py | Yes |
| O-W12 | The result when user-reported security is off or tests failed | "All steps are answered, but N items are not confirmed as working". "Setup finished" only when everything is on/pass. The CLAUDE.md definition of done still needs all of them. |
| O-W13 | Phase 4 O-18 / DV-15: should the "Fix..." dialog also appear inside the wizard? | No; keep it on the Host Check page. The wizard links there. |
| O-W14 | Remove the install DVD drives, not only eject them | Yes |
| O-W15 | CI for the GTK test files (the PROGRESS decision is already open) | Run them where GTK 3 typelibs exist. They are never skipped silently. The safety rules are enforced in pure code, so CI covers them anyway (W-D20). |
| O-W16 | `artifacts.py` (already recorded) | Not touched by this design |
| O-W17 | GPU hostdevs with `managed='no'` (joint with Phase 4; slice W0) | **Yes, before W1.** Every start path then fails safely while a host driver holds the card. If declined, the summary, confirmation, banner and guide warnings stay. A second alternative is the reviewer's variant, where the hostdevs stay out of the defined XML until the first gated start adds them; it would need a design revision of start and finalise. |
| O-W18 | v1 storage: image files and file volumes only, for the disk and the ISOs | Yes. Dedicated disks or partitions come after Phase 4's shared host-storage guard, never for the disk or ESP that holds Fedora. |
| O-W19 | Start Over only before Windows is installed and before finalisation | Yes. Later deletion goes through upstream's Delete dialog. |
| O-W20 | Remote connections in v1 | Keep them: pool-only storage, no host file reads, and a required acknowledgement at start. The alternative is to require a local qemu:///system in v1. |
| O-W21 | Manual "Prepare the GPU for the VM" commands in the guide before Phase 4 exists | Only after a host-safety review approves the exact commands and their rollback. Otherwise the guide waits for `bluevm-host setup-vfio`. |

---

## 12. Later (not v1)

- **W7, diagnostics export.** A pure `virtinst/bluevm/diagnostics.py` exports:
  - Host Check results;
  - versions (blueVM, libvirt, QEMU, kernel, marker and record);
  - the redacted inactive XML, built from a non-SECURE read with passwords,
    UUIDs and MACs replaced;
  - the provisioning record.

  It contains no credentials and no home paths unless the user opts in. A GTK
  "Export Diagnostics..." button goes into the Setup tab.
- **USB/input passthrough for direct mode** (O-W5). After it exists, direct
  mode can also switch the VGA off.
- **Dedicated disks or partitions** (O-W18), after Phase 4's shared
  host-storage guard exists.
- **Replacing `start-disk` and the `start-hostdev` checks** with Phase 4's
  shared guard function (SEC-04 item 5).
- **Mapping first-start libvirt errors** to specific advice, after item 9 of
  section 9 has been collected.
- **A functional install-time profile option**, if hardware item 3 shows that
  the firmware or Windows Setup appears only on the NVIDIA output. It would
  be a coordinated `profile.py` change, and it must pass the no-disguise
  rules.
- **A wizard-side Phase 4 fix button** (O-W13).
- **The result of the check as root in the Setup tab** (check-2, the huge page
  rules in section 4.7).
- **A qemu-ga channel** (O-W6).

---

## 13. Review disposition

**Summary of the two reviews:**
- **Safety, scope and UX** (`review-safety.md`): 1 blocker, 8 major, 11 minor
  and 4 nit findings.
- **Testability** (`review-tests.md`): 1 blocker, 9 major, 10 minor and 1 nit
  findings.

**Result:**
- **Accepted:** 43.
- **Partly accepted:** 2.
  - SAF-14: the fix method per folder cannot be recorded, because upstream's
    fixer does not report it.
  - T-08: case (c) keeps the volume, because SAF-06 applies.
- **Rejected:** none.

Section numbers in the table refer to this spec.

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| SAF-01 | blocker | accepted | **New rule (W-D16, O-W18):** in v1 the disk and both ISOs must be a regular file or a volume with `info()[0] == VIR_STORAGE_VOL_FILE`. <br>**Where it is checked:** <br>- `storage_problems` on the media page (§3.5); <br>- `guest_storage_problems` after every build and again in `create_vm` right before `defineXML` (§3.10 step 4.3); <br>- the `start-disk:<target>` ERROR at every start (§4.7), which also covers SCSI and storage hostdevs. <br>**Texts** name Fedora, native Windows and the shared ESP. <br>**Tests:** block volume, logical volume, `/dev` symlink, Create refused before any domain exists, gate ERROR, and mutants (§6.4, §6.5, §6.8). <br>The guide states the limit (§8 item 13). [V] `final_probe`: a block volume gives `<disk type='block'>`. |
| SAF-02 | major | accepted | **PCI classification by class code** (§4.7 table): <br>- a display function on a host driver is ERROR; <br>- any host-driver function outside a GPU slot is ERROR (iGPU on amdgpu, nvme, xhci_hcd, NIC, audio outside the slot); <br>- only GPU-slot audio is a WARNING; <br>- `start-boot-vga:<addr>` is ERROR locally; <br>- on remote connections, `start-hostdev-remote` is INFO plus `needs_ack`. <br>`HOST_DISPLAY_DRIVERS` is removed. USB hostdevs get the `start-usb` WARNING, and the direct-mode note no longer invites USB passthrough. <br>**Variant:** GPU slots are derived from the VM's own display-class functions instead of being recorded at Create. That needs no record field and also works for adopted records. <br>**Tests:** a fake-sysfs table covering every case (§6.4). Phase 4's shared guard replaces these items later (§12). |
| SAF-03 | major | accepted (owner decision O-W17) | **W-D18 and slice W0:** GPU hostdevs `managed='no'`, a coordinated `profile.py` change that is joint with Phase 4. <br>**Until W0 lands or Host Check reports Phase 4's `hook` as OK,** `start_paths_unguarded` drives four warnings: <br>- `summary-start-warning`; <br>- the Create confirmation text; <br>- the Setup-tab banner while `start-gpu-driver` is ERROR (§4.6, §5.3, §5.6, §5.8); <br>- the guide. <br>PROGRESS records the gap (W6). <br>**If O-W17 is declined:** the warnings stay, and the reviewer's alternative (hostdevs added only at the first gated start) is listed in O-W17 as a design revision. <br>Also §8 item 14 (ARSITEKTUR lines 91/100) and §9 item 9 (the refusal text). [V] The test driver cannot model the refusal. |
| SAF-04 | major | accepted, option (b) | **W-D17 and O-W5:** direct mode keeps the setup VGA, and finalisation removes only the DVD drives. The plan carries a notice that the console window is the keyboard and mouse path (§4.9). `display-direct-note` is rewritten (§5.3). <br>**Tests:** `wizard-final-direct.xml`, and no `CHANGE_VIDEO_NONE` in any direct-mode plan, with a mutant (§6.4, §6.8). <br>[U] two displays with the NVIDIA driver, and console input (§9 items 6 and 8). |
| SAF-05 | major | accepted | **Size (O-W2):** `suggest_disk_gib` = max(64, min(128, free − 20 GiB reserve)). A size above free − reserve is an error without `disk_growth_ack`; `check_page`, `build_preview` and `create_vm` all check it (W-D20). <br>**Texts:** the Create confirmation repeats the numbers and the growth sentence. The default pool gets a "same file system as the host system" warning. Free space was labelled "as libvirt last measured it" until POOL-2 (§3.4, §5.3, §5.6). <br>**Tests:** on the `small` pool (§6.5). <br>The ENOSPC pause is §9 item 19. |
| SAF-06 | major | accepted | **Create rollback** deletes the created volume only when no domain was defined, or when `lookupByUUIDString` fails with code 42 after the undefine (§3.10). <br>**`discard_vm`** deletes it only when all of these hold: the parsed disk used the path, the domain is gone, `disk_users()` minus the VM's own name finds nobody and no image built on the volume, and the key and the path match. Otherwise it keeps the volume with a notice ("runs until it stops; its disk was kept") (§4.8, W-D13). <br>**Tests:** a start during the undefine, a second VM, a failing undefine during the rollback, and mutants (§6.4, §6.5, §6.8). |
| SAF-07 | major | accepted | **Start Over** is visible only while the record is not adopted, holds no step entry other than `start-install`, `boot-from-dvd` and `storage-driver`, and the VM was never finalised, either by an entry or derived from the XML. Otherwise it is hidden, with a tooltip that points to upstream Delete (§4.6, O-W19). <br>Too-new, invalid and mismatched records get no Start Over. `discard_vm` enforces the rule in pure code, both for the record it is given and for the record stored in the VM (§4.8). <br>**RV-4 (decided 22 Dec 2026):** unticking every later answer and then `windows-installed` offers Start Over again. That stays allowed, so a wrong tick can be undone, but the confirmation never states that Windows is not installed: it says that the setup steps do not show it and what is lost if it is. No marker is added to the record. <br>**Tests:** each state, and a refusal before any undefine (§6.4). |
| SAF-08 | major | accepted | **`disk_users()`** uses `path_in_use_by` and `get_volmap`, for every name of the file (§3.4). The media page gives an error for: <br>- a running user VM; <br>- a backing file of another volume; <br>- other users without `disk_shared_ack`. <br>**Erase warning:** the media page, the summary and the Create confirmation always say Windows Setup can erase everything on the path. <br>**Re-check:** `create_vm` re-checks the users (§3.4, §3.10 step 2, §5.6). <br>**Tests** use the fixture volumes `used`, `busy`, `shared`, `base` and `overlay` (§6.5). |
| SAF-09 | major | accepted | **`readiness_items()`** (§4.7) runs in `build_preview`. The summary lists "Before the first start" with the gate texts (W-D19, §3.8, §5.3). <br>**Hand-off:** the GPU-page hand-off text is now §3.9. "Host Check shows how" appears only when a result for that address carries advice or an action. Otherwise the text names `bluevm-host setup-vfio` and the guide section, which gets manual commands only after a host-safety review (O-W21). <br>**Huge pages:** a shortfall is INFO when the `hook` result is OK. <br>**Limit stated:** the VM can be created but not started before `bluevm-host setup-vfio` has run on such hosts (§8 item 15, W6). |
| SAF-10 | minor | accepted | **`start_vm`** re-runs `run_host_checks` and `evaluate_start_gate` right before the start. A gate that now blocks raises `ActionError`, and a changed signature raises `GateChanged`, after which GTK shows the confirmation again (§4.8, §5.5). Tested (§6.4). |
| SAF-11 | minor | accepted | **Texts:** "The GPU stays reserved for VMs (vfio-pci) afterwards; the host display is not affected." The recovery command has the name of the VM; the first version had the UUID. This command is for the moment when the desktop is frozen: nobody can copy it then, and nobody types a UUID of 36 characters, so the question says "Write it down before the first start." The UUID stays for a name that `virsh` could read as an option, an id or the UUID of another VM: the name is used only when it has letters, digits, ".", "_" and "-", starts with a letter and has not the form of a UUID (gui-6, 23 December 2026). A separate remote recovery text uses that host's own console. "If the start fails, the VM stays shut off and you can try again." <br>**VM names** must match `^[A-Za-z0-9._-]+$` (§3.2, §3.4, §5.6). <br>**Tests** (§6.4, §6.5). |
| SAF-12 | minor | accepted | **Finalise and restore** keep libvirt's raw `XMLDesc(INACTIVE\|SECURE)` text (`CheckedDomain.raw_xml`). They read again right before the define and abort without a define when the text differs ("The VM changed while blueVM prepared the change. Try again."). The rollback defines the raw text (§4.4, §4.9). <br>**Test:** a wrapper changes the XML between the steps (§6.4). |
| SAF-13 | minor | accepted | **Strict record validation:** `setup-video` must be `vga`; the role is windows or virtio-win; the bus is sata; the target matches `^sd[a-z]+$`; step values follow the step kind; no control characters; the created-volume path and the user name are checked. <br>Anything else is a `RecordError`, so the VM is read-only and Reset is offered (§4.1). Record and libvirt text is shown with `set_text` or `xml_escape` (§5.2, §5.7). <br>**Tests** use forged values (§6.4). |
| SAF-14 | minor | partly | **Recorded:** the fixed folders, as `<access-fix dir= user=/>` in the record. The Setup tab lists them with undo commands (§3.6, §4.1, §5.8). <br>**Not recorded: the method per folder.** [S] `diskbackend.set_dirs_searchable` returns only an error dict and does not say whether it used an ACL or chmod, so the undo text gives both commands. <br>**Also changed:** the chmod fallback is described exactly; ignored folders keep their access warning and only the fix offer is dropped; the copy-to-pool alternative says it needs administrator rights (`sudo cp`) (§5.6). |
| SAF-15 | minor | accepted | **First start** (not adopted, no steps) uses `createWithFlags(VIR_DOMAIN_START_RESET_NVRAM)`. On `VIR_ERR_INVALID_ARG`/`NO_SUPPORT` it falls back to `create()` with a notice (§4.8). <br>**Tests:** the test driver exercises the fallback ([V] code 8); a `RecordingDomain` exercises the flag path (§6.4). <br>Hardware: §9 item 13. |
| SAF-16 | minor | accepted | **Force Off** is enabled in every active state. `domain_state` maps paused, suspended, stopping and crashed, and the paused `state_text` explains a full host disk (§4.6). <br>**Tests:** evaluate tests for each state (§6.4). |
| SAF-17 | minor | accepted | **Restore Setup Display** is offered whenever the VM is inactive and has exactly one video of model `none`. It gives back `record.setup_video`, or `vga` when that is absent, and the confirmation names the model (§4.6, §4.9, §5.6). <br>**Test:** an adopted final XML (§6.4). |
| SAF-18 | minor | accepted | **Before Create:** `display-lg-prereq` on the display page lists the client, the matching host version, the dummy plug or monitor, and the shared-memory permission as a host-preparation step (§5.3). <br>**After Create:** stage help texts (§4.5). The Setup tab's `display_hint` shows the SPICE address and port from the live XML, and after finalisation the note that the console has no picture (§4.6). |
| SAF-19 | minor | accepted | **"Setup finished"** appears only when every report is `on` and every test is `pass`. Otherwise the text is "All steps are answered, but %(count)d items are not confirmed as working:" with the list. "these are your answers" is kept (§4.6, O-W12). <br>**Tests** (§6.4). |
| SAF-20 | minor | accepted | **New hardware item:** §9 item 3. <br>**Help line** on `boot-from-dvd`: "If the console stays black, look at the monitor on the NVIDIA card" (§4.5). <br>**Later:** a functional install-time profile option, as a coordinated `profile.py` change, if hardware confirms the problem (§12). |
| SAF-21 | nit | accepted | **Relabelled:** [S] for libvirt keeping the UUID, NVRAM and TPM across a define, and [U] for Windows keeping its reports (§4.5). Before the define, the summary says "configured for UEFI with Secure Boot" (§4.9). |
| SAF-22 | nit | accepted | **Qualified:** "never refreshes" and "no pool changes" cover blueVM's own code only. The upstream storage browser embeds `vmmHostStorage`, and virt-manager refreshes pools on connect (§3.4). Since POOL-1 the window has libvirt refresh them too (§3.3). |
| SAF-23 | nit | accepted (second option) | **`check_page`** has no HostFS argument. It checks local paths with `os.path` on real paths, like `profile.py`, and tests use real `tmp_path` files for both (§3.4, §6.1). |
| SAF-24 | nit | accepted | **Network:** a `start-network:<name>` item per network interface source of the guest (§4.7). <br>**Cancel and close** ask first when the choices differ from the defaults (§5.4). <br>**Pool:** its UUID is compared with the preview in `check_page` and `create_vm` (§3.4, §3.10). <br>**Tests** (§6.4, §6.5). |
| T-01 | blocker | accepted | **Import ban** (§5.2 rule 1, W-D21): no `virtManager/bluevm` module imports `vmwindow`, `createvm`, `manager`, `host`, `systray`, `vmmenu`, `addhardware`, `details.*` or `lib.graphwidgets` at module level. The console handler imports lazily. <br>**W3 stand-in:** it installs itself with `monkeypatch.setitem(sys.modules, ...)`, and any signature check reads `vmwindow.py` with `ast` (§6.6). <br>**Tests:** <br>- the pure AST guard in `tests/test_bluevm_gtkguard.py` runs in CI without GTK (§6.7); <br>- a GTK-guarded subprocess import test runs without `DISPLAY`/`WAYLAND_DISPLAY` (§6.6). <br>[V] `tests-probe-imports.out` (SIGABRT). |
| T-02 | major | accepted | **The async job contract is now specified (§5.5):** <br>- `_create_job` stores the result and turns a `CreateError` into `set_error(message, details + leftovers)`; <br>- `_create_finished_cb(error, details)`; <br>- setup actions use `simple_async_noshow(..., simplecb=False, errorcb, finish_cb)` with an `_Action` per job, which says how it ended; <br>- the console opens only after success. <br>**W3 stand-in:** `FakeAsyncJob` routes through the real `asyncjob.cb_wrapper` and `_simple_async_done_cb`. <br>**Tests:** leftovers shown, no "Traceback", no console after a failed start, and `ActionError.details` reaching `show_err` (§6.6). |
| T-03 | major | accepted | **Invariant reworded:** `device_keys(after) == device_keys(build_guest(fresh_conn, final_options(options)))`, with `fresh_conn = utils.URIs.openconn(uri)` and the build never defined (§4.9, §6.4). <br>**Fixture:** static domains use fixed UUIDs other than the predictable one, and a clone or second runtime VM gets an explicit `guest.uuid` (§6.1, §6.2). |
| T-04 | major | accepted | **Reason corrected:** [V] `CHECKPOINTS_METADATA` (0x10) and `TPM` (0x20) give code 8 on the test driver. <br>**Undefine ladder:** full, then reduced (which keeps `NVRAM` when the XML has an NVRAM path, because [S] QEMU refuses a plain undefine while the file exists), then plain. `DiscardResult` gains `undefine_level` and `may_remain` (§4.8). <br>**Tests** with `RecordingDomain`: the flag sets with and without `<nvram>`, success of the first call, every step failing, and a failing volume delete (§6.4). |
| T-05 | major | accepted | **The real `_verify_finalized` is kept.** <br>**Seven tamper cases:** <br>- the marker stripped; <br>- the record stripped; <br>- the sound model changed; <br>- `apply_plan` skipping the video change; <br>- another UUID after the define; <br>- the rollback define failing (which names `virsh edit`, with no second exception); <br>- the define itself failing (no rollback define). <br>Each case asserts the raw SECURE rollback and no finalize entry (§4.9, §6.4). <br>**New mutants:** delete each post-check condition, and roll back with non-SECURE XML (§6.8). |
| T-06 | major | accepted | **Password test:** with `passwd='s3cret'` on the SPICE graphics, the password must survive finalise, restore and a forced rollback in `XMLDesc(INACTIVE\|SECURE)`, and appear in no log record at DEBUG level (§6.4). <br>**Mutant:** "read without SECURE" (§6.8). Every write path reads with `secure=True` (§4.4). |
| T-07 | major | accepted | **Code (§4.4):** every action calls `require_bluevm_domain` first, and `clear_record` is removed (T-21). <br>**Parametrised refusal matrix (§6.4).** <br>- Actions: `write_record`, `update_record`, `reset_record` (except the mismatch target), `start_vm` with an empty gate, `force_off`, `apply_finalization`, `restore_setup_display` and `discard_vm`. <br>- Targets: `plain-vm`, `win11-newer`, a transient runtime domain and a mismatched record. <br>- Each case asserts unchanged XML, metadata and state, and no lifecycle call. <br>Also: `start_vm` on a running VM is refused before `create()`. |
| T-08 | major | partly | **Adopted:** cases (a) to (h) with new and existing disks, including (f) problems before any write, (d) a failing volume install, (e) every undefine failing, and (g) a start during the rollback (§6.5). <br>**New mutant:** "rollback deletes a volume this run did not create" (§6.8). <br>**Rejected expectation, case (c):** when the stored marker is stripped, `discard_vm` refuses, so the VM that was just defined still exists and refers to the volume. Deleting that volume would break SAF-06, because the VM can still be started by Run or virsh, and [V] `vol.delete` succeeds under a running domain (`safety_probe.out`). The volume is kept and named in `CreateError.leftovers` (§3.10). |
| T-09 | major | accepted | **Code:** `checker` and `fixer` are keyword-only (§3.6). <br>**Tests:** `forbid_real_access` (in `tests/bluevm_testutil.py`) backs an autouse fixture in every wizard and provisioning test file. It makes `check_path_search`, `fix_path_search`, `set_dirs_searchable` and `is_path_searchable` fail the test (§6.1, §6.2). Other tests check that `build_preview` forwards its checker with exactly the expected paths, and that `fix_access` passes exactly the folders and the user (§6.5). <br>**Mutant:** "build_preview drops the checker" (§6.8). |
| T-10 | major | accepted | **Pure enforcement (W-D20):** <br>- `start_vm(..., acknowledged=False)` refuses before any libvirt call when `shown_gate.needs_ack` (step 0), and again when the fresh gate needs it (§4.8); <br>- `fix_access(..., ignored_dirs=)` filters the folders itself (§3.6); <br>- the order rule `conn.is_remote()` before `local_hostfs` (§4.7). <br>**Tests:** zero HostFS reads on the remote URI, refusal without the acknowledgement, the start with it, and `fix_access` with ignored folders. GTK tests only check pass-through (§6.4, §6.5, §6.6). |
| T-11 | minor | accepted | **§6.1 rewritten:** a fresh `openconn` gives fresh driver state; first-poll parsed objects are shared; never mutate `fetch_all_*()` results; in-use tests use static domains or the parsed guest. <br>**Restart-resume test:** it opens a second connection on the static `win11-recorded` (§6.4). <br>The cache is listed in §10. |
| T-12 | minor | accepted | **Code:** `gather_host_facts(conn, hostfs=None, topology=None)` (§3.3); `ncells = conn.getInfo()[4]`, with free pages summed over the cells (§4.7). <br>**Tests** pass the amd-6c12t-apu topology (§6.2). |
| T-13 | minor | accepted | **Fixture:** gains the inactive pool `offline` and the inactive network `isolated` (§6.2). <br>**Tests:** `state_snapshot` must be equal before and after every read-only function and every refused action (§6.4, §6.5). <br>**Code:** `create_vm` checks `pool.isActive()` before `build_vol_install` (§3.10). <br>**Mutant guard:** a `StorageVolume.pool` setter guard catches "check_page builds a StorageVolume". |
| T-14 | minor | accepted | **Outcomes specified (§4.6, §4.8, §4.9):** <br>- (a) the start succeeded but the record write failed: a notice, with `start-install` implied by the active VM; <br>- (b) the create and the error write both failed: the message keeps the start error; <br>- (c) the finalise define is kept, finalize is derived from the XML, and a notice is returned; <br>- (d) restore rolls back on a tamper; <br>- (e) `isActive` flips just before the define: refused without a define. <br>**Tests:** one W1 test each (§6.4). |
| T-15 | minor | accepted | **Code:** v1's separate name lookup is dropped, and `vol_install.validate()` is the check ([V] it raises "already in use") (§3.10). "Used that path" is read from the parsed guest, not from `path_in_use_by` (§4.8). <br>**Test:** a matching key with the disk pointing elsewhere keeps the volume (§6.4). |
| T-16 | minor | accepted | **Test infrastructure (§6.6):** <br>- `import_ui_modules(*names)` in `tests/bluevm_gtkstub.py`, which sanitises the environment before importing Gtk; <br>- `FakeConfig`; <br>- `FakeDomain` and an extended `FakeConn`, with names checked against `vmmDomain` and `vmmConnection`; <br>- checkbox confirmations through `warn_chkbox` without a title, with `FakeErr` dialogs bound by `_bind`; <br>- a registry of every pure function the GTK modules call. <br>**Code:** the module-attribute call rule (§5.2); `disconnect_by_obj` on selection change and in cleanup; the `_reverting` flag (§5.5). Each has a test. |
| T-17 | minor | accepted | **Registration:** sorted insertion inside the existing blocks (§2). <br>**Test files:** <br>- W3 keeps the underscore aliases for Phase 4 S10; <br>- `test_bluevm_ui.py` is handed over from the round-2 UI agent to W3, then to W5; <br>- W1 owns every fixture object W1 and W2 need. <br>**Registration test:** the pure `tests/test_bluevm_registration.py`, owned by whichever of W1 and Phase 4 S9 lands first, uses AST i18n detection (§6.7). |
| T-18 | minor | accepted | **Lint fixes (§4.5, §4.8, §5.9):** <br>- `StepDef.help_text`; <br>- `raise ... from e`; <br>- formatting after `_()`/`ngettext()`; <br>- unused handler arguments named to match `.pylintrc`; <br>- the module-level pylint disables in the GTK test files. |
| T-19 | minor | accepted | **Record XML (W-D22):** built with ElementTree, with no XMLBuilder or XMLProperty in `provisioning.py` (§4.1). <br>**Tests:** both XML backends run through the `xml_backend` fixture in `tests/bluevm_testutil.py` (§6.1, §6.2). |
| T-20 | minor | accepted | **Tests added (§6.4, §6.5):** <br>- unknown steps kept on rewrite; <br>- duplicate steps are now a `RecordError`, because no blueVM writer produces them; <br>- no write-back on migration; <br>- the listing states `none` and `invalid`; <br>- the `start-media` remote and no-HostFS branches; <br>- a non-QEMU `conn_problem`; <br>- security never inferred from the XML. <br>**Settled:** a missing `boot_vga` file gives False (§3.3). <br>**Rule:** globals are read at call time (§4.3). |
| T-21 | nit | accepted | **Removed:** `clear_record`, and the per-role rebuilds (one summary problem now carries the profile message, §3.8). <br>**Moved:** "connection not active" goes to GTK (§3.7). <br>**Kept:** remote support, as owner decision O-W20, with T-10 applied. |

### Findings of the rehearsal of 23 December 2026

In the rehearsal somebody used the real program on a virtual screen in a throwaway
Fedora 45 VM, as the owner would. A second VM confirmed each finding. These rows
are about the wizard. The rows guiw-c1 and guiw-c2 come from an independent check
of the fixes.

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| gui-2 | minor | fixed | **Problem:** the wizard kept 4 GiB of memory for the host, the start hook 4 GiB and what QEMU needs, about 560 MiB. A size between the two passed the wizard and never started. <br>**Fix:** `plan.py` and the wizard take the numbers of `qemuhook.py`. The error names the largest size that works on this host, and the number field ends there (§3.1, §3.4, §5.3, §5.4). <br>**Tests:** the wizard and the hook agree on every size of the host memory from 8 to 64 GiB (§6.5). |
| gui-8 | minor | fixed | **Problem:** "Browse..." of the two ISO fields opened the list of the storage pool, where a downloaded file is not. <br>**Fix:** it opens the file chooser, first in the Downloads folder. An ISO in a pool has its own button, "From a Storage Pool...". On a remote connection only the storage browser exists, behind "Browse..." (§5.3, §5.4). <br>**Tests:** §6.6. |
| gui-17 | minor | fixed | **Problem:** the wizard took any file as an ISO, also a text, and each of the two ISO files in the other's field. The user found out at a black screen. <br>**Fix:** the media page reads the header of a local file: is it an ISO image, is it complete, and which of the two is it (§3.5)? <br>**Tests:** §6.5. |
| gui-18 | minor | fixed (the wizard) | **Problem:** nothing said that another VM has the card and runs. <br>**Fix:** the GPU page and the summary name each other VM with the card, and whether it runs now. That is no error: several VMs can have the card, but only one of them can run (§3.3, §3.4, §3.8). <br>**Tests:** §6.5, §6.6. |
| gui-20 | minor | fixed | **Problem:** after Create virt-manager did not know the new disk, so Edit > Delete in the same session left the file behind without a word, up to 70 GB. <br>**Fix:** the wizard has virt-manager refresh the pool, after a failed Create too, and the Setup tab after Start Over with the deletion of the disk (§5.5). <br>**Tests:** §6.6. |
| guiw-c1 | minor | fixed | **Problem:** the page where the user chooses the files did not show the warning about another ISO in the virtio-win field. It came first on the summary, below the part that shows without scrolling. <br>**Fix:** `iso-warnings` shows it as soon as a button has filled the field. After a typed path Forward stays on the page once (§5.3, §5.4). <br>**Tests:** §6.6. |
| guiw-c2 | minor | fixed | **Problem:** no test noticed when the content of an ISO in a pool was not checked, when the block size in its header was ignored, when a FIFO was opened, or when the file chooser started in a folder that the user cannot read. The code was right. <br>**Fix:** tests (§6.5, §6.6). |

#### In the Setup tab, the blueVM menu and the start check

From the same rehearsal. These rows
are about the Setup tab, the blueVM menu and the start check.

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| gui-1 | minor | fixed | **Problem:** virt-manager selects nothing when it starts, so the first click in the blueVM menu failed every time. <br>**Fix:** the menu takes the only connection there is. With several it still asks to select one (§5.1). <br>**Tests:** §6.6. |
| gui-3 | minor | fixed (the Setup tab) | **Problem:** libvirt puts 211 characters before what the hook says, so the dialog of a refused start had no room for the reason. <br>**Fix:** `hook_reason()`: the dialog, the record and the line "The last try on this page failed" have only what the hook says, and Details has the whole text (§4.8, §5.7). <br>**Tests:** §6.4, §6.6. |
| gui-4 | minor | fixed | **Problem:** "The start fails unless the pages are reserved first" is untrue with the hook, and nothing said beforehand that the hook would refuse a VM that is too big, or a host whose memory is full. <br>**Fix:** the text names the hook and its command, and the new item `start-memory` asks the rule of the hook itself (§4.7). <br>**Tests:** 30 combinations of numbers against the hook (§6.4). |
| gui-5 | minor | fixed | **Problem:** every failed start sent the owner to the Host Check, which had nothing to show about it. <br>**Fix:** no such sentence after a refusal of the hook, and after another error only when the check of this start found something (§4.8). <br>**Tests:** §6.4. |
| gui-6 | nit | fixed | **Problem:** the rescue command for a frozen desktop had a UUID of 36 characters. <br>**Fix:** the name of the VM where `virsh` cannot misread it, and "Write it down before the first start." This changes SAF-11 (§4.12, §5.6). <br>**Tests:** §6.4. |
| gui-7 | nit | left as it is | virt-manager's own dialog wraps a text at 80 characters and then once more. `virtManager/error.py` is a file of upstream. blueVM keeps its texts for this dialog short, and puts commands into Details (§5.5). |
| gui-9 | minor | fixed | **Problem:** the entry about the graphics card was titled with two PCI addresses, and "Bind it to vfio-pci at boot first" named no command. <br>**Fix:** one entry with the name of the card, one line for each function, the command and the restart (§3.9, §4.7, §5.8). <br>**Tests:** §6.4, §6.6. |
| gui-10 | minor | fixed | **Problem:** the start check only looked whether an ISO exists. In a home folder that is closed for QEMU the start failed with a raw text. <br>**Fix:** the start check asks what the wizard asks, for every file of the VM, and the Setup tab has the wizard's Fix Permissions. The question before Create names the button too (§3.6, §4.7, §5.6, §5.8). <br>**Tests:** §6.4 to §6.6. |
| gui-11 | nit | fixed | **Problem:** after Start Over nothing named the permission that Fix Permissions gave, because the record with the undo commands was gone. <br>**Fix:** the notice after Start Over has them, in Details, where nothing cuts them (§4.8, §5.5). <br>**Tests:** §6.4, §6.6. |
| gui-12 | nit | fixed | **Problem:** after Start Over without the tick nothing said that the disk is still there. With a second VM the page changed to that VM at once, as if nothing had been deleted. <br>**Fix:** the notice names the deleted VM, and each disk that stays with the option of the wizard for it. It stays open when the page changes (§4.8). <br>**Tests:** §6.4, §6.6. |
| gui-13 | minor | fixed | **Problem:** after the finalisation every start opened a console without a picture, and the hint called it black. <br>**Fix:** the console opens after a start only while the VM has an emulated display. Open Console asks first without one, and the hint quotes what the window says (§4.6, §5.5, §5.6). Phase 5 goes on from here. <br>**Tests:** §6.4, §6.6. |
| gui-14 | nit | fixed | **Problem:** "not working yet" counted the answers "unknown" and "not tested". <br>**Fix:** "not confirmed as working" (§4.6). <br>**Tests:** §6.4. |
| gui-18 | minor | fixed (the start check) | **Problem:** nothing said that another VM runs with the card. The hook then gave low memory as the reason. <br>**Fix:** the item `start-card-user` with the name of that VM (§4.7). <br>**Tests:** §6.4. |
| gui-19 | nit | fixed | **Problem:** "The last try failed: Start" stayed although the VM was started since, for example in the main window. <br>**Fix:** the page hides the error of a start while the VM runs, and the next write drops it from the record (§4.4, §4.6). <br>**Tests:** §6.4, §6.6. |
| gui-21 | minor | fixed | **Problem:** Continue Setup ignored the VM that is selected in the main window. With two VMs the owner could answer steps for the wrong one. <br>**Fix:** it opens the selected VM when that is one of blueVM (§5.1). <br>**Tests:** §6.6. |
| gui-22 | nit | fixed | **Problem:** two steps of "Drivers and updates" said what to install, but not where it is. <br>**Fix:** help texts with the file on the DVD and the web page (§4.5). <br>**Tests:** §6.4. |
| (no id) | nit | fixed (the menu and the Setup tab) | **Problem:** a connection fails with "Timeout was reached" when nobody answers the password window for 30 seconds, and no text said so. <br>**Fix:** the menu and the Setup tab say "enter the password within 30 seconds when a window asks for it" (§5.1). The other two texts are check-3 below. <br>**Tests:** §6.6. |

### Check of these fixes, 23 December 2026

Somebody who had not written the fixes checked each of them in the code and in the
real program, and planted 28 bugs. The tests caught 26 of these. The other two, a
second VM that runs with the card and Fix Permissions for a VM without Start, have
a test now (section 6.8).

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| check-1 | minor | fixed | **Problem:** the start check took a file in a folder that keeps the user out for one that is gone, so the start ended with the raw text of gui-10. <br>**Fix:** "no permission" is not "gone" any more, and the folder is an error like every other closed one. Folders that blueVM cannot look at block nothing alone, because upstream's check calls them closed also after QEMU got access. An ISO in such a folder is "not checked", with its path, instead of "gone" (§4.7). <br>**Tests:** §6.4. |
| check-2 | minor | later | **Problem:** the result `hook` of the check as root never reaches the Setup tab, so two of the three texts of gui-4 cannot appear. <br>**Decision:** the text that appears is true in both cases. §4.7 describes the step, which belongs to `window.py` and `hostcheck.py` of Phase 4's slice S10. |
| check-3 | nit | fixed | **Problem:** the Host Check page (`virtManager/bluevm/hostcheck.py`) and the wizard (`virtManager/bluevm/wizard.py`) send the user to connect again without the 30 seconds. <br>**Fix:** both say so now. <br>**Tests:** §6.6. |
| check-4 | nit | fixed | **Problem:** the command after a failed undo did not name the connection, so `virsh` of a normal user does not find the VM. <br>**Fix:** the URI of the connection, and the VM as in the Start confirmation (§4.9). <br>**Tests:** §6.4. |
| check-5 | nit | fixed (the text) | **Problem:** the error of a start is back after a stop when nothing was stored while the VM ran. <br>**Fix:** the page says "The last try on this page failed", which stays true. It does not write while it reads, because that could lose an answer of the user (§4.6). <br>**Tests:** §6.6. |
| check-6 | nit | fixed | **Problem:** part D of the hardware checklist in Phase 4 (its section 14) tells what a start did before gui-10. <br>**Fix:** the sentence says that the Setup tab does not start the VM then and offers the same button. |

### Found while the guide was written, 23 December 2026

The author of the wizard guide and the reviewer of that guide found these. The
first one was seen on libvirt's test driver too.

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| POOL-1 | minor | fixed | **Problem:** the media page showed the free space of the time when virt-manager connected, because libvirt measures a pool only at a refresh. After the user had made room for the disk, the page still said "Choose at most 62 GiB", and nothing said that virt-manager had to be started again. For the same reason a file of a pool that was deleted by hand stopped Create. <br>**Fix:** `refresh_pools()`. The workers of the window have libvirt refresh the pools before they read the host facts, one refresh at a time, and check a page with an error again (§3.3, §5.4, §5.5). Pools of the type `netfs` keep the old number: their refresh can wait without an end. <br>**Tests:** §6.5, §6.6. |
| POOL-2 | nit | fixed | **Problem:** "as libvirt last measured it" tells the owner nothing, and since POOL-1 the number is as new as the page. <br>**Fix:** the words are gone from the media page, the summary and the question before Create (§3.4, §5.3, §5.6). <br>**Tests:** §6.5, §6.6. |
| POOL-3 | nit | left as it is | **Problem:** who clicks into the field for the disk size, which shows 75, and types 70 gets 7570. Seen on a virtual screen with GTK 3.24.52: Tab selects the number, and so does the wizard when it sets the focus after an error, so typing replaces it. A click selects nothing, as in every field of GTK. The guide says to delete the number first. |

### Check of the refresh, 23 December 2026

An independent check of POOL-1 to POOL-3 used the real window on a virtual
screen, with libvirt's test driver, and planted 15 bugs. Three of them passed
all tests; each fails at least one test now (section 6.8).

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| POOL-N1 | minor | open | **Problem:** two places of the Setup tab still use the lists of the last refresh. After a file of any active pool was deleted by hand, Start Over keeps the disk that it should delete, and its notice says how to delete it. After the ISO of an install was deleted from a pool, the start check says that it is there, so only the start itself fails. Both are safe: no data is lost. <br>**Open:** `setup.py` and `provisioning.py` did not belong to this change. For Start Over, `refresh_pools()` before the deletion is enough. Its price: an overlay on an unplugged disk is off the lists then and does not protect its base image any more (§3.4). The start check must not refresh, because that can wait without an end (§3.3). There "the file is gone" has to win over the list, which changes the rule `start-media` (§4.7). |
| POOL-N2 | minor | fixed | **Problem:** three planted bugs passed all tests: a refresh that libvirt always refuses, a lock that stays closed after an unexpected error, and a missing line in the log. <br>**Fix:** tests only; the program was right. <br>**Tests:** §6.5, §6.6. |
| POOL-N3 | nit | fixed | **Problem:** after a failed Create the text sent the user to Connection Details, although the window refreshes the pools itself by then. <br>**Fix:** the text says to click Create again, and names Connection Details only for the case that this fails too (§3.10). <br>**Tests:** §6.5, §6.6. |
| POOL-N4 | nit | left as it is | **Problem:** once the storage browser of the wizard was opened, the window stands still for a moment after each refresh, and longer with many files in the pool. <br>**Decision:** a limit (§5.5). |
| POOL-N5 | nit | fixed | **Problem:** the docstring of `_read_facts()` said that libvirt gets one refresh at a time from the window. That holds for its workers only. <br>**Fix:** it says so now, and so does §5.5. |
