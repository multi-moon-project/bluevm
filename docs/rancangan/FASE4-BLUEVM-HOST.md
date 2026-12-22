> **Catatan untuk pembaca (21 Desember 2026).** Ini rancangan teknis final (v3) Fase 4 blueVM. Isinya ditulis dalam bahasa Inggris karena menjadi spesifikasi langsung untuk kode dan tes.
>
> - **Status:** rancangan final. Status implementasi tiap bagian (S1–S13) dicatat di [PROGRESS](../PROGRESS.md#fase-4-helper-host-bluevm-host-dan-hook-libvirt), bukan di sini.
> - **Review:** rancangan v1 direview untuk keamanan operasi root (34 temuan) dan kemampuan uji (26 temuan). Rancangan v2 lalu diverifikasi silang (38 butir terbuka), dan v3 diverifikasi tujuh kali, termasuk penyelarasan dengan keputusan pemilik O-W17 (`managed='no'`). Review berhenti setelah verifikasi ketujuh karena tidak ada lagi temuan blocker atau major. Sisa 5 temuan minor dan 19 nit dikerjakan oleh bagian implementasi yang memiliki teksnya (bagian 19.6). Tanggapan tiap temuan ada di bagian 19.
> - **Rujukan:** `[F: n.m]` menunjuk ke [fakta platform Fase 4](FASE4-FAKTA-PLATFORM.md). Rujukan ke `map.md`, `review-security.md`, `review-tests.md`, `spec-v1.md`, dan berkas probe adalah berkas kerja yang tidak disimpan di repo.
> - **Hardware:** belum ada isi rancangan ini yang dicoba di host Fedora asli. Hal yang harus dicek di hardware ada di bagian 14 dan 16.

# blueVM Phase 4 design, final (v3): `bluevm-host` and the libvirt qemu hook

Status: final design after the security review (`review-security.md`, 34 findings), the testability review (`review-tests.md`, 26 findings) the cross-check of v2 (38 open items) and seven verifications of v3. The implementation status of each slice is kept in `docs/PROGRESS.md`, not here. Section 19 lists every finding and what changed; section 19.3 lists the v3 changes, section 19.4 the changes after round 3, section 19.5 those after round 4, and section 19.6 the findings that are still open, with the slice that fixes each.
Date: 2026-12-21. Upstream base: 12909e1ef.

Inputs:
- docs/ROADMAP.md, "Fase 4", plus the "Fase 6" paragraph on nouveau and `/dev/dri`.
- docs/ARSITEKTUR.md, these sections: "Komponen", "Alur saat VM dinyalakan", "Pembagian resource" (hugepage strategy), "Profil Desktop Hardware" point 3, "Aturan modifikasi kode" and "Risiko dan mitigasi".
- docs/PROGRESS.md, "Fase 4", and its recorded test baseline.
- The codebase map `map.md` (a working file, not kept in the repo) and the verified platform facts in [FASE4-FAKTA-PLATFORM.md](FASE4-FAKTA-PLATFORM.md), cited as `[F: n.m]`.
- `spec-v1.md` and the two reviews, cited as `SEC-nn` and `T-nn`.

Out of scope:
- The T0–T5 queue and everything in docs/TEKNIK-DESKTOP.md: no artifact audit or normalization, no kvm hidden state, no hyperv vendor_id, no SMBIOS/sysinfo overrides, no CPUID or timer changes, no ACPI tables, no MAC OUIs, no device renaming.
- Anything that hides or disguises virtualization from guest software.
- `virtinst/bluevm/artifacts.py` (neither used nor extended) and `virtinst/bluevm/profile.py` (Phase 4 does not change it, and the profile builder stays pure; `managed='no'` on every GPU hostdev comes from wizard slice W0, owner decision O-W17, section 8).

Conventions:
- "Host path" means an absolute path on the real host, such as `/etc/modprobe.d/x.conf`. Every host path is resolved under `env.root`, which is `/` in production and a pytest `tmp_path` in tests.
- Python floor is 3.9: no `match`, no runtime `X | Y`, no `zip(strict=)`, no `tomllib`.
- ruff and black at 100 columns. Log calls use lazy `%` arguments. `_()` and `ngettext()` take named placeholders whenever a string has more than one argument; formatting happens outside the call.
- "Root-only" means a file or command that an unprivileged user cannot read or run on Fedora 45.

### Main changes from v1

1. No caller-chosen libvirt URI reaches the root process: `--connect` is gone (SEC-01).
2. The installed entry point is a blueVM-owned privileged wrapper (`#!/usr/bin/python3 -IB`) that fixes umask, fds 0–2, rlimits and the environment before importing anything (SEC-02, SEC-14).
3. The command safety rules live in one place: a `Runner.run()` template shared by the real and fake runners; store bookkeeping is defined; the hook self-test is an explicit allowed argv (T-01).
4. Signals are turned into a cancel flag at safe points; children run in their own session and inherit the setup lock; a logind inhibitor is held (SEC-03).
5. The hook guard covers host storage (block devices, partitions, ESP, swap, btrfs members), the host keyboard, and `interface type='hostdev'`, through one pure function shared with `check` (SEC-04).
6. `install-hooks` and `check` verify that SELinux lets `virtqemud_t` execute `virt_hook_t` files; the boolean is no longer mentioned (SEC-05).
7. Hugepage accounting uses persistent pages (`nr − surplus`), write-ahead ledger states for allocation and release, and a host floor of 2 GiB available after an overhead estimate (SEC-06, SEC-07, T-05, T-06).
8. Open records no longer trap the user: `rollback --abandon`, and the emergency exits run when they do not overlap (SEC-08). Removed kernels are "gone", not failures (SEC-09).
9. `setup-iommu` is simpler: grubby is the only writer in both directions, refusals cover mixed entries, duplicates and `igfx_off`, and the rescue entry keeps the old arguments (SEC-10, SEC-11, T-16).
10. Tests: no shared-state leaks (cwd, umask, signals), a host-process guard, a denying HostFS for unprivileged paths, frozen-copy crash simulation, an end-to-end flow test and a read-only matrix (T-02 … T-13, T-22).
11. Slices: S0 is merged into S1, all simulators live in `tests/bluevm_fakes.py`, packaging lines land with the files they package, and the order is explicit (T-08).

---

## 0. Decisions at a glance

| ID | Decision | Grounds |
|---|---|---|
| P4-1 | One program `bluevm-host`, implemented in `virtinst/bluevm/hostcli.py` with plain argparse (`allow_abbrev=False`, no `fromfile_prefix_chars`). It is installed from the blueVM-owned template `data/bluevm/bluevm-host.in` by `configure_file` in `data/bluevm/meson.build`, so the root `meson.build` is not edited. The `./bluevm-host` source script carries the same prologue. | map: entry point; SEC-02 |
| P4-2 | Three layers. Read-only inspection: `hostinspect.py`, `setupcheck.py` and the `check_*` providers. Pure planners: the `plan_*` functions. Host-touching code: `hostrun.py` (Runner), `hostwrite.py` (HostWriter), the `Step.apply/undo` methods, and `qemuhook.PoolIO` / `qemuhook.Ledger`. Each safety rule has exactly one enforcement point. | project rule; T-01 |
| P4-3 | Every persistent host change is a journaled transaction under `/var/lib/bluevm/`: write-ahead record, backups, verification after apply, automatic restore on failure, `rollback`, and `rollback --abandon` for records that cannot be rolled back. | Phase 4 done criteria; SEC-08 |
| P4-4 | **D-01 default: bind every function of the passthrough GPU slot to vfio-pci at boot** (`/etc/modprobe.d/bluevm-vfio.conf` with `options vfio-pci ids=` and `softdep <driver> pre: vfio-pci`, `/etc/dracut.conf.d/bluevm-vfio.conf` with `force_drivers+=" vfio-pci "`, initramfs rebuild). Command pair `setup-vfio` / `remove-vfio`. No udev `mutter-device-ignore` rule in Phase 4. Because the profile's GPU hostdevs use `managed='no'` (O-W17), early binding is a precondition of every start of a blueVM VM (section 8). | [F: 3.2], [F: 3.3], [F: 3.5]; O-W17 |
| P4-5 | `setup-iommu`: never adds a parameter on AMD. On Intel it adds `intel_iommu=on` (or `intel_iommu=on,igfx_off` when `igfx_off` is already set) only when the DMAR table exists and the kernel made no IOMMU groups. `iommu=pt` only with `--iommu-pt`. | [F: 1.x]; SEC-10 |
| P4-6 | Kernel arguments change only through grubby: one `--update-kernel=ALL` call plus one per-entry call that keeps the rescue entry on the old arguments. Refused on ostree/Atomic, sdubby/systemd-boot, UKI, `$kernelopts` entries and non-BLS GRUB. Never `grub2-mkconfig`. No byte restores of `/etc/kernel/cmdline` or `/etc/default/grub`. | [F: 2.1–2.7]; SEC-11; T-16 |
| P4-7 | The hook is one stdlib-only file, `virtinst/bluevm/qemuhook.py` (`#!/usr/bin/python3 -IB`), copied byte for byte to `/etc/libvirt/hooks/qemu.d/bluevm`. It acts only on `prepare begin`, `started begin` and `release end`, only for domains with the blueVM marker. It never writes stdout and never imports or calls libvirt. | [F: 4.1–4.8]; SEC-28 |
| P4-8 | Hook guard, a safety net and not a security boundary: it refuses to start a blueVM domain that would take the firmware boot display, a GPU still driven by a host driver, host storage (any block device behind a mounted filesystem, swap, btrfs member, the ESP, or a partition of such a disk, also through an `nvme` disk), or a host keyboard (USB or Bluetooth). Disk and hostdev types it does not classify are refused (fail closed). The same pure guard runs in `check`. Whether its refusal comes before libvirt's own detach of a managed PCI device depends on an order that H-10 records (section 7.7). | ARSITEKTUR host-device rule; SEC-04; R4-S-02 |
| P4-9 | polkit: one English-only `.policy` file, one action per subcommand selected by `exec.path` plus `exec.argv1`, every action `auth_admin` (no `_keep`). No JavaScript `.rules` file. | [F: 6.1–6.6]; O-5 |
| P4-10 | GUI protocol: unprivileged `--dry-run --json` first, then `pkexec --disable-internal-agent <helper> <op> ... --yes --json --expect-plan <digest>`. The digest covers the plan's intent; root-only facts may only add refusals. | [F: 6.3]; SEC-10 item 4 |
| P4-11 | SELinux stays enforcing and Secure Boot stays on. No boolean is toggled and no permissive domain is added. `install-hooks` refuses when the loaded policy would stop libvirt from executing the hook. | [F: 4.10], [F: 8.3]; SEC-05 |
| P4-12 | The root process takes no caller-chosen URI, path or file; it is isolated (`-IB`, fixed umask, sane fds and rlimits, scrubbed environment, no HOME-based logging) and refuses to change a container instead of the host. | SEC-01, SEC-02, SEC-14, SEC-34 |

---

## 1. Files

### 1.1 New files

| Path | Kind | Purpose | Slice |
|---|---|---|---|
| `bluevm-host` | new | Source-tree entry script (mode 100755) with the shared privileged prologue | S1 |
| `data/bluevm/bluevm-host.in` | data | Template of the installed privileged wrapper (`#!@PYTHON@ -IB`, prologue, `@PKGDIR@`) | S1 |
| `data/bluevm/meson.build` | data | Installs the wrapper, the polkit policy and the tmpfiles entry | S1 |
| `data/bluevm/org.bluevm.host.policy.in` | data | polkit actions, English only, `@BINDIR@` substituted | S1 |
| `data/bluevm/bluevm.tmpfiles.conf` | data | `d /run/bluevm 0755 root root -` and `d /run/bluevm/hugepages 0700 root root -` | S1 |
| `virtinst/bluevm/hostcli.py` | new | argparse, dispatch, confirmation, rendering, exit codes, `SUBCOMMANDS`, `CHECK_PROVIDERS`, the `check` command | S1 |
| `virtinst/bluevm/hostrun.py` | new | `HostEnv` (with `HOST_TOUCHING_FIELDS`), `Runner` template, `RealRunner`, `CommandResult`/`CommandError`/`CommandTimeout`, `resolve_tool`, `resolve_hook`, `ROOT_ONLY_PATHS`, signal guard, logind inhibitor, NSS seam, `SelinuxfsAccess`, `call_with_deadline`, privileged logging | S1 |
| `virtinst/bluevm/hostinspect.py` | new | Read-only snapshots: CPU, IOMMU, cmdline, boot backend, kernels, PCI/DRM/holders, memory, SELinux, Secure Boot, container, services, package managers | S2 |
| `virtinst/bluevm/setupcheck.py` | new | Core setup checks registered in `CHECK_PROVIDERS` | S2 |
| `virtinst/bluevm/hostwrite.py` | new | `HostWriter`, `FileState`, `SELinuxLabeler`, component-wise path allowlist | S3 |
| `virtinst/bluevm/txn.py` | new | `Change`, `Plan`, `Refusal`, `Step`, `FileStep`, `DirStep`, lazy `STEP_KINDS`, `TxStore`, engine (apply, restore, rollback, abandon) | S3 |
| `virtinst/bluevm/txncmd.py` | new | `history` and `rollback`, and the `setup-transactions` check | S3 |
| `virtinst/bluevm/qemuhook.py` | new | The libvirt hook (stdlib only): dispatch, page accounting, ledgers, `PoolIO`, host inventory, pure guard, self-test | S6 |
| `virtinst/bluevm/vfio.py` | new | `setup-vfio` / `remove-vfio`: planner, file renderers, `InitramfsStep` | S5 |
| `virtinst/bluevm/hooks.py` | new | `install-hooks` / `remove-hooks`, `ServiceReloadStep`, the `hook`, `selinux-hooks`, `host-devices` and `domain-guard` checks | S7 |
| `virtinst/bluevm/hugepagecmd.py` | new | `hugepages status`, `alloc` and `free`; translated hook-code texts; the `hugepages-capacity` check | S8 |
| `virtinst/bluevm/bootargs.py` | new | `setup-iommu`: snapshot, `plan_setup_iommu()`, `KernelArgsStep`, recovery text | S4 |
| `virtinst/bluevm/hostclient.py` | new | GTK-free pkexec client for the GUI | S9 |
| `tests/bluevm_fakes.py` | test | Shared fakes and simulators, the registries `SIMULATORS`, `ENV_SEAMS` and `HOST_DEFAULTS`, isolation fixture. Created in S1; afterwards coordinator-owned and append-only per slice | S1 (+ appends) |
| `tests/bluevm_propcheck.py` | test | pytest plugin for the gate: fails the run when an `XMLProperty` declared in a `virtinst.bluevm` module was never read or set (section 12.6) | S1 |
| `tests/test_bluevm_fakes.py` | test | Self-tests of the fakes' base; apart from one item each of S2 and S5, other slices test their parts of the fakes in their own test files | S1 (+ one item each from S2 and S5, section 13) |
| `tests/test_bluevm_hostcli.py` | test | Parser, confirmation, exit codes, rendering, JSON, `check` | S1 |
| `tests/test_bluevm_hostrun.py` | test | Runner template, `RealRunner` with a recording spawn, tools, prologue, tripwire matrix | S1 |
| `tests/test_bluevm_registration.py` | test | Data-driven registration: meson, POTFILES, `.ui`, wrapper, spec `%files`, skip scan, import rules | S1 |
| `tests/data/testdriver/bluevm-ref.xml` | data | Test-driver node devices matching `SysfsBuilder.reference_host()` (real reference IDs) | S1 |
| `tests/test_bluevm_hostinspect.py`, `tests/test_bluevm_setupcheck.py` | test | Inspection and core checks | S2 |
| `tests/test_bluevm_hostwrite.py`, `tests/test_bluevm_txn.py` | test | HostWriter, engine, crash and rollback | S3 |
| `tests/test_bluevm_qemuhook.py` | test | Hook dispatch, accounting, guard, inventory, no-libvirt proofs | S6 |
| `tests/test_bluevm_vfio.py`, `tests/data/bluevm/vfio/*.conf` | test | setup/remove-vfio and golden files | S5 |
| `tests/test_bluevm_hooks.py`, `tests/data/bluevm/hooks/volumes.xml` | test | install/remove-hooks and their checks; the test-driver storage pools of the volume case of `domain-guard` (R6-H-03) | S7 |
| `tests/test_bluevm_hugepagecmd.py` | test | hugepages commands | S8 |
| `tests/test_bluevm_bootargs.py` | test | setup-iommu | S4 |
| `tests/test_bluevm_hostclient.py`, `tests/test_bluevm_policy.py` | test | pkexec client; policy, spec and tmpfiles checks | S9 |
| `tests/test_bluevm_hostflow.py` | test | End-to-end flow on one fake host and the read-only matrix | S12 |
| `tests/data/bluevm/tools/*`, `tests/test_bluevm_tooltranscripts.py` | test | Recorded answers of the real tools with placeholder ids, and their replay tests (H-20): a bounded sample of grubby cases from the trial on Fedora 45, later the other tools | S2 (grubby, `grubby-*.json`, section 19.8); S13 |
| `docs/BLUEVM-HOST.md` | doc | User guide (Indonesian, O-13): commands, recovery, manual removal of every artifact, hardware checklist | S11 |
| `virtManager/bluevm/hostsetup.py`, `ui/bluevm-hostsetup.ui` (optional) | new | GUI "Fix..." dialog through `hostclient` | S10 |

### 1.2 Changed blueVM-owned files

| Path | Change | Slice |
|---|---|---|
| `virtinst/bluevm/hostfs.py` | Public `tripwire_armed()` (the old `_tripwire_armed` stays as an alias). `HostAccessForbidden(RuntimeError)` is defined here, the lowest layer, and the tripwire raises it with the existing message (existing tests that expect `RuntimeError` still pass; `hostrun` re-exports it, T-NF-07). Strict read methods `read_bytes`, `lstat`, `readlink`, `listdir_strict` that raise `OSError`. Public `resolve(hostpath)`, and `walk(hostpath)`, which also returns every directory in which that walk looked a name up (for `resolve_tool`, section 5.1). Test-only `deny=` parameter (patterns with the kinds `dir`, `file` and `link`) and `check_access(hostpath, op)`, a no-op without a deny set (section 12.1). | S1 |
| `virtinst/bluevm/hostcheck.py` | `advice_text(result)` (moved from the GTK module, same msgid), vendor-aware `_iommu_advice()`, `CheckResult.action` (default None) and `CheckResult.note` (default False; added with S2, section 4.3) | S1 |
| `virtManager/bluevm/hostcheck.py` | `_advice_text()` delegates to `hostcheck.advice_text()`; strings unchanged | S1 |
| `tests/test_bluevm_hostcheck.py`, `tests/test_bluevm_util.py` | Advice tests; HostFS confinement list extended to the new methods, recorder also records `os.open` | S1 |
| `docs/PROGRESS.md`, `docs/ARSITEKTUR.md` | Status, start flow with early binding, location table (`tests/bluevm_fakes.py`, `./bluevm-host`, `data/bluevm/`), deviations | S11 |
| `virtManager/bluevm/meson.build`, `ui/meson.build` (blueVM block), `tests/test_bluevm_ui.py`, `virtManager/bluevm/hostcheck.py` | Optional GUI slice, after S1 | S10 |

**Shared registration lines** (one line per slice, added by the coordinator at merge time; never edited in parallel):
- `virtinst/bluevm/meson.build`: the source list.
- `po/POTFILES`: the existing `# blueVM:` block.
- `hostcli.SUBCOMMANDS` and `hostcli.CHECK_PROVIDERS` (S1 creates both, empty except `check`).
- `txn.STEP_KINDS` (S3 creates it with `file` and `dir`).
- `tests/bluevm_fakes.py`: each slice appends its simulator section, which registers its simulators in `SIMULATORS`, its `HostEnv` seams in `ENV_SEAMS` and its production defaults in `HOST_DEFAULTS` (S1 creates the three registries; section 12.2).

### 1.3 Upstream hook lines (each marked `# blueVM:`), all in S1 except the epoch

| File | Lines added |
|---|---|
| `data/meson.build` | After `subdir('icons')`: `# blueVM: bluevm-host entry point, polkit policy and tmpfiles entry` and `subdir('bluevm')` |
| `virt-manager.spec.in` | In `%files common`: `# blueVM: bluevm-host helper, its polkit policy and runtime directories`, then `%{_bindir}/bluevm-host`, `%{_datadir}/polkit-1/actions/org.bluevm.host.policy`, `%{_prefix}/lib/tmpfiles.d/bluevm.conf`. In the header (22 Dec 2026): a `# blueVM:` comment with `Epoch: 1`, and the epoch in `verrel` (section 11.3) |

`pyproject.toml` is **not** changed (T-25): pre-commit passes shebang scripts to black and ruff, and the gate (section 12.6) passes `./bluevm-host` and the wrapper template explicitly. The only other edits to upstream files are new lines inside their existing `# blueVM:` blocks: `po/POTFILES` (coordinator, per slice) and `ui/meson.build` (S10 only). No other upstream file changes: not the root `meson.build`, not `po/meson.build`, not `scripts/`, not `tests/conftest.py`, not `tests/data/codespell_dict.txt`.

---
## 2. Layering and the host environment

```
                          hostcli.py  (argparse, render, confirm, exit codes, SUBCOMMANDS, CHECK_PROVIDERS)
       +-------------+-----------+-----------+-----------+------------+-------------+
       |             |           |           |           |            |             |
  setupcheck     bootargs      vfio        hooks    hugepagecmd    txncmd     hostcheck (existing)
       |             \           |           /           |            |
  hostinspect ------- plan_*() pure planners ----        |            |
       |                    \     |     /                |            |
  HostFS (read-only)         txn.py (Plan, Step, TxStore, engine) ---+
                                 |            \
                           hostwrite.py     hostrun.py (HostEnv, Runner template)

  qemuhook.py (stdlib only): parse_domain, plan helpers, guard_domain + host_inventory (pure over a
                             reader), PoolIO (confined reader + pool writes), Ledger (/run), run_hook()
```

Rules:
- `plan_*`, `parse_*` and `guard_domain` are pure. They take snapshot objects and return values, a `Plan` or `Refusal`s. They never touch the host and never call a Runner.
- `inspect_*` functions and `check_*` providers read through `HostFS` (or the hook's reader) and may run **read-only** commands through the Runner.
- Only these change the host: `Step.apply()` / `Step.undo()`; `HostWriter`; `qemuhook.PoolIO.set_persistent()` / `compact()`; `qemuhook.Ledger.save()` / `delete()`; `TxStore` bookkeeping, which goes through `HostWriter`.

**One enforcement point per rule (T-01).**
1. Commands: `Runner.run()` is a template method in `hostrun.py`. It applies the tripwire first, then validates `argv[0]` and applies the step rule, then calls `_execute()`. `RealRunner` and `FakeRunner` override only `_execute()`.
2. Files: `HostWriter` applies the path allowlist, the step rule, the tripwire, safe directory walking and labelling.
3. Runtime pools and ledgers: `PoolIO` and `Ledger`, each with its own root and tripwire.

**The step rule.** A mutating Runner call, or a HostWriter change to a path outside the state store, while `env.active_step is None` raises `HostChangeOutsideStep`. The engine sets `env.active_step` to the step around every `Step` method that can change the host: `snapshot`, `apply`, `verify_applied`, `undo`, `after_undo_all` and `verify_undone` (so the `dracut` rebuilds and the `systemctl` reload of the derived steps' `after_undo_all` are allowed, T-NF-09), and back to None after each. Store bookkeeping is the only exception: HostWriter writes and removes under `/var/lib/bluevm` and `/run/bluevm` (always unlabelled, so new files inherit the directory's context), and the Runner call `restorecon <dir>` where `<dir>` is exactly `/var/lib/bluevm`, `/var/lib/bluevm/transactions` or `/run/bluevm`. The hugepage commands use `PoolIO` and `Ledger` directly, behind their own confirmation (section 6.4).

**The hook-lock rule (SEC-06).** libvirt holds a domain's lock while that domain's hook waits for `hugepages.lock`, so no code calls libvirt, prompts or writes output while it holds `hugepages.lock`. Only `qemuhook.prepare_pages`, `mark_started`, `release_pages`, `alloc_manual`, `free_manual` and `release_stale` take that lock. Every other ledger read (`hugepages status`, `remove-hooks`, check #11, step 1 of `free --stale`) reads the files without it: a ledger is replaced by `rename`, so a read sees a whole file. VM names are resolved through libvirt only after those reads. Tests with a fake connection that raises while the lock is held, and a recording lock, cover `hugepages status`, `alloc`, `free`, `free --stale`, `remove-hooks` and check #11 (section 12.3).

**Bounded waits (SEC-18).** Every wait in bluevm-host has a limit, so a privileged run always ends, and the GUI's non-cancellable wait (section 9.2) ends with it:
- Runner commands: `TIMEOUTS`, then `killpg` (section 5.1).
- The setup lock: 30 s. `hugepages.lock`: 60 s. The rpm lock: non-blocking. The initramfs undo's wait for a running `dracut` or `kernel-install`: `vfio.BUILDER_WAIT_SECONDS` (300 s) per undo (section 6.2).
- The logind inhibitor call: a 10 s D-Bus timeout, best effort.
- libvirt: `env.connect()`, `hostcheck.run_host_checks()`, each provider call that uses `conn` (checks 7 and 11), the query of `free --stale`, and the name lookups of `hugepages status` and `remove-hooks`. Each runs through `env.call_with_deadline(fn, LIBVIRT_DEADLINE_SECONDS)` (60 s). A call that does not return in time raises `LibvirtTimeout`. Callers treat it like an unreachable libvirt: `check` reports the `libvirt` ERROR ("libvirt did not answer within 60 s") with an advice of its own ("libvirt is busy; a VM may be starting. Try again later."), because libvirt's lists wait while a VM starts with a slow hook, `free --stale` refuses `libvirt-unreachable`, and names fall back to UUIDs. After a timeout the connection is dropped and no further libvirt call is made in that run. The production `call_with_deadline` runs the call in a daemon thread and stops waiting at the deadline. No lock is held during a libvirt call (the hook-lock rule), so an abandoned call holds nothing.

### 2.1 `HostEnv` (in `hostrun.py`)

`HostEnv` holds every input bluevm-host takes from the host. Production uses the defaults; `bluevm_fakes.make_env()` injects every field.

| Field | Production default | `make_env()` default |
|---|---|---|
| `root` | `/` | `tmp_path / "root"` |
| `hostfs` | `HostFS(root)` | `HostFS(root, deny=ROOT_ONLY_PATHS)` when `euid != 0`, else `HostFS(root)` |
| `euid` | `os.geteuid()` | `0` (parameter) |
| `trusted_uid`, `trusted_gid` | `0`, `0` (required owner of tools, directories, store, locks; also the `fchown` target) | `os.getuid()`, `os.getgid()` |
| `environ` | `os.environ` | `{}` (parameter) |
| `clock()` | aware UTC `datetime.now` | `FakeClock`: starts at `FIXED_NOW`, +1 s per call; `advance(s)` adds `s`, `hold(t)` makes every call return `t` until `release()`; `recover()` continues it (section 12.2, R2-tests-NF-B) |
| `boottime()` | `time.clock_gettime(time.CLOCK_BOOTTIME)` | fake, starts at 1000.0, settable |
| `monotonic()`, `sleep(s)` | `time.monotonic`, `time.sleep` | fake pair: `sleep` advances `monotonic` |
| `rand_hex(n)` | `secrets.token_hex` | counter: `"0001"`, `"0002"`, ... |
| `stdin`, `stdout`, `stderr`, `isatty()` | `sys.*`, `stdin.isatty()` | `io.StringIO`, scripted TTY answers |
| `disk_free(hostpath)` | `os.statvfs` → `(free_bytes, total_bytes)` | fixed table per host path |
| `runner` | `RealRunner(env)` (`popen=None`: the production spawn) | `FakeRunner(env)` with the handlers of `SIMULATORS` |
| `writer` | `HostWriter(env, faults=env.faults)` | from `ENV_SEAMS` (S3): `HostWriter(env, faults=FaultPlan)` |
| `labeler` | `SELinuxLabeler(env)` | from `ENV_SEAMS` (S3): the same class over `FakeRestorecon`, xattrs from a dict |
| `pool_io`, `ledger` | `PoolIO(root)`, `Ledger(root, ...)` | from `ENV_SEAMS` (S6): over the fake root (`SimKernel` where pools matter) |
| `nss` | `SystemNSS()` (pwd/grp) | `FakeNSS(users, groups)` |
| `selinux_access(scon, tcon, tclass, perms)` | selinuxfs `access` query (section 4.1) | scripted function; by default every permission is allowed |
| `selinux_create(scon, tcon, tclass)` | selinuxfs `create` query (section 4.1) | scripted function; by default returns `scon` (no domain transition) |
| `call_with_deadline(fn, seconds)` | runs `fn` in a daemon thread; `LibvirtTimeout` after `seconds` (section 2) | calls `fn` inline; a test can script a `LibvirtTimeout` |
| `rpm_lock()` | rpm transaction lock (section 5.1) | fake context manager with a `busy` flag |
| `inhibit(what, why)` | logind block inhibitor, best effort | recording fake |
| `signal_guard()` | `SignalGuard` (section 5.1) | `FakeSignals`; tests raise signals at chosen points |
| `process_setup()` | `os.chdir("/")` when privileged | recording fake |
| `connect()` | `cli.getConnection("qemu:///system")` | injected (test-driver connection, or a raising function) |
| `code_dir` | host path of the directory that contains the imported `virtinst` package | `/usr/share/virt-manager` inside the fake root: a fresh copy of the package files, written byte for byte with explicit modes (0755 directories, 0644 files), never with `copy2` or `copytree`, which would keep the 0777 modes of a DrvFs checkout (T-NF-12) |
| `packaged_hook_path` | `<code_dir>/virtinst/bluevm/qemuhook.py` | the same path inside that copy |
| `log_path` | `/var/log/bluevm-host.log` when privileged, else None | None |
| `faults` | None | `FaultPlan` (section 12.2) |

`writer`, `labeler`, `pool_io` and `ledger` are created on first use, with a function-level import of `hostwrite` or `qemuhook`, so `hostrun` (S1) imports neither at module level (T-NF-06). `make_env()` sets them from the `ENV_SEAMS` factories that the S3 and S6 sections of `tests/bluevm_fakes.py` register; before those slices merge nothing in S1 uses them.

Internal state: `active_step` (set by the engine around every `Step` method that can change the host, section 2), `phase` (`"apply"` or `"undo"`, set by the engine; it decides whether another program that works on boot files fails the step, section 5.1), `cancel` (set by the signal guard), `inherit_fds` (the setup-lock fd while held; it is an `flock` lock, which children keep through the inherited fd).

`env.privileged` is `euid == 0`. `env.requested_by_uid()` returns `PKEXEC_UID` or `SUDO_UID` when they are plain digits, else `euid`; it is recorded, never trusted.

**Tripwire (T-03).** While `hostfs.tripwire_armed()` is true, nothing in bluevm-host may reach the real host. `HostAccessForbidden` is defined in `hostfs.py` as a subclass of `RuntimeError` and re-exported by `hostrun` (T-NF-07). These raise it:
- `HostEnv.__init__`, when a field of `hostrun.HOST_TOUCHING_FIELDS` is not passed explicitly, or when the `root` it gets resolves to `/`, so tests can only build a `HostEnv` through `make_env()` (T-NF-08). The fields are `root` (its production default is the real `/`, so code that joins paths onto `env.root` without a tripwire of its own, such as `SELinuxLabeler` or `resolve_tool`, can never reach the host; R1-tests-NF-B), `hostfs`, `runner`, `nss`, `selinux_access`, `selinux_create`, `rpm_lock`, `inhibit`, `signal_guard`, `process_setup`, `connect`, `disk_free`, `log_path`, `environ`, `code_dir` and `packaged_hook_path`.
- `RealRunner.__init__`, when `popen` is None (the production spawn) or `env.root` resolves to `/`, so nothing runs before the check, not even the tool lookup (T-NF-01).
- The production objects themselves: `HostFS`, `HostWriter` and `TxStore` when their root resolves to `/`; `SystemNSS`, `SelinuxfsAccess` (both queries), the rpm lock, the inhibitor, the default `connect()`, the default `disk_free` and `hostclient`'s default spawn always.
The hook's `PoolIO`, `Ledger` and default logger raise `qemuhook.HookTripwire`, a `RuntimeError` subclass defined in the hook, instead, because the hook imports nothing from virtinst (section 7). Tests record every tripwire exception, wherever it is caught (section 12.1, R2-tests-NF-C).

### 2.2 Import rules

- `qemuhook.py` imports only `errno`, `fcntl`, `json`, `os`, `re`, `stat`, `sys`, `syslog`, `time` and `xml.etree.ElementTree`. No relative imports, no `_()`, no `subprocess`, `socket`, `ctypes`, `importlib`, `libvirt`, `virtinst` or `gi`. Section 12.4 enforces this.
- Every other new module may import `virtinst` code. None imports `virtManager`, `gi.repository.Gtk` or `gi.repository.Gdk`. Only `hostrun.py` imports `gi.repository.Gio`/`GLib`, lazily inside the logind inhibitor. `hostclient.py` is GTK-free.
- `hostrun.py` imports `hostwrite` and `qemuhook` only inside the functions that create the lazy `HostEnv` fields (section 2.1), never at module level.
- `detect.py` is reused for PCI classification: `hostinspect.pci_devices()` builds `detect.PCIDeviceInfo` objects from sysfs, so `detect.gpus_from_devices()` and `detect.assess_iommu()` work without libvirt.

---

## 3. CLI

### 3.1 Entry points and the privileged prologue

The installed `/usr/bin/bluevm-host` is generated by `configure_file` from `data/bluevm/bluevm-host.in` with `PYTHON` = `/usr/bin/python3` (or `python3.full_path()` when that is another file, section 11.2) and `PKGDIR = pkgdir` (SEC-02):

```python
#!@PYTHON@ -IB
# bluevm-host: blueVM host helper, generated from data/bluevm/bluevm-host.in.
# It may run as root through pkexec or sudo; see docs/BLUEVM-HOST.md.
import os
import sys

# --- blueVM privileged prologue: keep identical in ./bluevm-host ---
os.umask(0o022)


def _bluevm_prologue():
    import resource
    import signal

    for fd in (0, 1, 2):
        try:
            os.fstat(fd)
        except OSError:
            null = os.open("/dev/null", os.O_RDWR)
            if null != fd:
                os.dup2(null, fd)
                os.close(null)
    # Ignored signals and the blocked mask survive execve and pkexec: an ignored SIGCHLD
    # would make every child's exit status read as 0
    for sig in signal.valid_signals():
        if sig not in (signal.SIGKILL, signal.SIGSTOP):
            try:
                signal.signal(sig, signal.SIG_DFL)
            except (OSError, ValueError):
                pass
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    signal.pthread_sigmask(signal.SIG_SETMASK, ())
    root = os.geteuid() == 0
    for name in ("RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_NPROC", "RLIMIT_CPU",
                 "RLIMIT_AS", "RLIMIT_DATA"):
        res = getattr(resource, name)
        hard = resource.getrlimit(res)[1]
        limits = [hard]
        if root:
            # Raising a hard limit needs CAP_SYS_RESOURCE; without it keep the hard limit
            limits.insert(0, max(hard, 1024) if name == "RLIMIT_NOFILE" else resource.RLIM_INFINITY)
        for limit in limits:
            try:
                resource.setrlimit(res, (limit, limit))
                break
            except (ValueError, OSError):
                pass
    if root:
        keep = ("LANG", "LANGUAGE", "TERM", "PKEXEC_UID", "SUDO_UID")
        env = {k: v for k, v in os.environ.items() if k in keep or k.startswith("LC_")}
        env.update(PATH="/usr/sbin:/usr/bin", HOME="/root")
        os.environ.clear()
        os.environ.update(env)
    sys.dont_write_bytecode = True


_bluevm_prologue()
# --- end of blueVM privileged prologue ---

sys.path.insert(0, "@PKGDIR@")

from virtinst.bluevm import hostcli  # noqa: E402

hostcli.runcli()
```

- `-I` ignores `PYTHON*` variables, the user site directory and the script directory; `-B` writes no bytecode, so a root run never creates `__pycache__` with the caller's umask. RPM installs ship byte-compiled modules (`%py_byte_compile`); meson installs have none, which is why `-B` matters.
- pkexec does not reset the umask, fds 0–2 or rlimits [F: 6.3], nor the inherited signal dispositions and blocked mask (the security review); the prologue does, before any import that could create a file. Every catchable signal goes back to `SIG_DFL`, then Python's own startup state is restored (`default_int_handler` for SIGINT, SIGPIPE and SIGXFSZ ignored), and the blocked mask is cleared, so children inherit neither (S-NF-08).
- Rlimits: as root the prologue first sets FSIZE, CPU, AS, DATA and NPROC to `RLIM_INFINITY` and NOFILE to at least 1024, soft and hard. Raising a hard limit needs `CAP_SYS_RESOURCE`, which root on the host has; where it is missing (a container with Docker's default capability set) that call fails and the prologue still raises each soft limit to its current hard limit, as it does for a normal user (R2-tests-NF-A).

`./bluevm-host` (repo root, mode 100755) runs the same prologue. As root it first re-executes itself isolated:

```python
#!/usr/bin/env python3
# Convenience wrapper for running bluevm-host from the git tree
import os
import sys

if os.geteuid() == 0 and not (sys.flags.isolated and sys.flags.dont_write_bytecode):
    # As root, run again isolated: no PYTHONPATH, no user site, no bytecode in the checkout
    os.execv(sys.executable, [sys.executable, "-IB", os.path.abspath(__file__), *sys.argv[1:]])

# --- blueVM privileged prologue: keep identical in data/bluevm/bluevm-host.in ---
...  (byte-identical block)
# --- end of blueVM privileged prologue ---

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from virtinst.bluevm import hostcli  # noqa: E402

hostcli.runcli()
```

A privileged run whose code directory (`env.code_dir`) is not trusted prints this warning on stderr: "Running as root from %(path)s, which is not owned by root: anyone who can write there can run commands as root." (SEC-17). `hostrun.code_trusted(env, hostpath)` decides it: `hostpath` and every directory above it up to `/` must be a real directory or file (not a symlink) owned by `env.trusted_uid`, with neither the group nor the other write bit. The walk uses `env.hostfs.lstat()` on host paths, so it stops at the HostFS root: in tests the fake root, never the real `/tmp` above `tmp_path` (T-NF-12). `install-hooks` applies the same test to `env.packaged_hook_path` (section 6.3).

`hostcli.main(argv=None, env=None)` returns an int:
1. Parse arguments first; `--help`, `--version` and usage errors return before any `HostEnv` or logging exists (T-18).
2. Build `env` (or use the injected one), call `env.process_setup()` (T-04), set up logging (below), dispatch.
3. `runcli()` calls `sys.exit(main())`. Outside a transaction, `KeyboardInterrupt` gives exit 1 with "Interrupted"; any other uncaught exception gives exit 1 with "Unexpected error: %(error)s" and a pointer to the log.

Logging (SEC-14):
- Privileged: `/var/log/bluevm-host.log`, opened with `O_WRONLY|O_CREAT|O_APPEND|O_NOFOLLOW|O_CLOEXEC`, mode 0600, owner checked with `fstat`; renamed to `.1` when larger than 4 MiB at start. HOME and XDG variables are never used.
- Unprivileged: `cli.earlyLogging()` and `cli.setupLogging("bluevm-host", debug, False)` as in virt-install.
- `--debug` adds a stderr handler. Tests have `log_path=None`, and `run_cli` restores `tests.setup_logging()` in `finally`.

### 3.2 Commands

| Command | Root | Changes host | Specific options |
|---|---|---|---|
| `check` | no; root adds detail | no | `--setup-only` (skip the libvirt host checks and the domain checks), `--json` |
| `setup-iommu` | yes (except `--dry-run`) | BLS entries, `/etc/kernel/cmdline` and `GRUB_CMDLINE_LINUX`, all through grubby | `--iommu-pt` |
| `setup-vfio` | yes (except `--dry-run`) | 2 config files, initramfs images (restart needed) | `--gpu BDF` |
| `remove-vfio` | yes (except `--dry-run`) | the same files and images | none |
| `install-hooks` | yes (except `--dry-run`) | `/etc/libvirt/hooks/qemu.d/bluevm`, the directories if missing, a virtqemud reload | `--from-source` |
| `remove-hooks` | yes (except `--dry-run`) | the same, plus stray `.bluevm-*` files in `qemu.d` | none |
| `hugepages status` | no; root adds the ledgers | no | `--json` |
| `hugepages alloc` | yes (except `--dry-run`) | runtime pool, until `free` or restart | `--profile {default,balanced}` or `--gib N`; `--page-size {2M,1G}` |
| `hugepages free` | yes (except `--dry-run`) | runtime pool | `--stale` |
| `history [TXID]` | no for the list; root for details | no | `--json` |
| `rollback (TXID or --last)` | yes (except `--dry-run`) | the inverse of the transaction, or only the record's state with `--abandon` | `--abandon` |

Common options on every changing command: `--dry-run`, `-y/--yes`, `--json`, `--expect-plan DIGEST`. Global options: `-d/--debug`, `--version`. There is no `--connect`: `check` and `hugepages free --stale` always use `qemu:///system` through `env.connect()` (SEC-01, DV-13).

### 3.3 Argument validation

The parser is `argparse.ArgumentParser(prog="bluevm-host", allow_abbrev=False)` without `fromfile_prefix_chars`; subparsers inherit `allow_abbrev=False`. Values are validated in `type=` functions and again before use:

| Input | Validator |
|---|---|
| subcommand | fixed choice from `SUBCOMMANDS` |
| `--gpu` | `^([0-9a-fA-F]{4}:)?[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$`, normalized by `detect.PCIAddress.from_string` |
| `--gib` | int 1–4096, checked against MemTotal later |
| `--profile`, `--page-size` | fixed choices |
| TXID | `^[0-9]{8}T[0-9]{6}Z-[a-z][a-z-]{2,30}-[0-9a-f]{4}$` |
| DIGEST | `^sha256:[0-9a-f]{64}$` |
| every other option | a flag without a value |

No free-form string reaches a command line, a path, a URI or a file name. Section 10.3 lists every input the root process reads.

### 3.4 Common flow of a changing command (`hostcli.run_operation`)

```text
 1 snapshot = op.inspect(env, args)            # read-only; unprivileged runs see less
 2 plan     = op.plan(snapshot, args)          # pure; root-only facts may only add refusals
 3 render the plan (text, or keep it for JSON)
 4 if plan.refusals:                  exit 8   # nothing changed (includes "container")
 5 if not plan.changes or plan.satisfied: "Nothing to do." (+ notes); exit 0   # section 5.3
 6 if args.dry_run:                   exit 0
 7 if not env.privileged:             "Needs root: run 'sudo bluevm-host ...' or use blueVM"; exit 9
 8 if args.expect_plan and args.expect_plan != plan.digest(): exit 10 (JSON carries the new plan)
 9 if not args.yes:
       if args.json:                  exit 3 with a JSON refusal (never prompt with --json, T-22)
       if not env.isatty():           "Refusing to change the host without confirmation ..."; exit 3
       if not confirm(env, _("Apply these changes?")): exit 3
10 result = txn.apply(env, store, op.name, argv, plan,
                      replan=lambda: op.plan(op.inspect(env, args), args))
       # locks, then re-plans; a different digest exits 10 (section 5.5)
11 render the result after every lock is released; exit 0, 6, 7, 8, 10 or 11
```

`confirm()` prints `"%(question)s [y/N] "`, accepts `y`, `yes`, `_("y")` and `_("yes")`, and treats an empty line, EOF or anything else as No. `virtxml.prompt_yes_or_no` is not used because it loops on EOF. No lock is held while waiting for an answer.

### 3.5 Exit codes (`hostcli.EXIT_*`)

| Code | Name | Meaning |
|---|---|---|
| 0 | `EXIT_OK` | Done, nothing to do, or `check` found only OK/info results |
| 1 | `EXIT_ERROR` | Unexpected error |
| 2 | `EXIT_USAGE` | Usage error (argparse; text on stderr only, also with `--json`) |
| 3 | `EXIT_NOT_CONFIRMED` | Declined, no TTY and no `--yes`, or `--json` without `--yes` |
| 4 | `EXIT_CHECK_WARNINGS` | `check`: warnings, no errors |
| 5 | `EXIT_CHECK_ERRORS` | `check`: at least one error |
| 6 | `EXIT_FAILED_RESTORED` | A step failed or the run was cancelled; the previous state was restored and verified |
| 7 | `EXIT_RESTORE_INCOMPLETE` | A restore or rollback is incomplete; manual steps are printed and the record stays open |
| 8 | `EXIT_REFUSED` | A precondition is not met; nothing changed |
| 9 | `EXIT_NEEDS_ROOT` | A changing command was run without root |
| 10 | `EXIT_PLAN_CHANGED` | `--expect-plan` does not match, or the plan changed between preview and lock |
| 11 | `EXIT_BUSY` | Lock timeout: another bluevm-host run, an orphaned child of one, or the hook is busy |

126 and 127 are never used; pkexec uses them for "dialog dismissed" and "not authorized" [F: 6.4].

### 3.6 Text output

`check`:
```
blueVM host check

[OK] KVM virtualization
     The kvm_amd module is loaded.
[Error] Passthrough GPU binding at 0000:01:00.0
     0000:01:00.0 (display, 10de:2482): driver nouveau; /dev/dri/card1 and /dev/dri/renderD129 exist.
     0000:01:00.1 (audio, 10de:228b): driver snd_hda_intel.
     How to fix: Run "sudo bluevm-host setup-vfio" and restart. The integrated GPU keeps driving the desktop.
...
1 check failed.
```
Each header is `_("[%(status)s] %(title)s")` with `status_text()`; detail lines are indented five spaces, then `advice_text()`; the last line is `summarize()`. VM names, paths and tool output are passed through `hostrun.printable()`, which replaces control characters with `\xNN` (SEC-24).

Plan preview of a changing command:
```
bluevm-host will make these changes:

  Create /etc/modprobe.d/bluevm-vfio.conf (0644 root:root)
    +# Managed by bluevm-host. Run "bluevm-host remove-vfio" to undo.
    +# bluevm-format: 1
    +options vfio-pci ids=10de:228b,10de:2482
    +softdep nouveau pre: vfio-pci
    +softdep snd_hda_intel pre: vfio-pci
  ...
  Back up 3 initramfs images (212 MiB) to /var/lib/bluevm/transactions/<txid>/
Not changed: <things explicitly left alone>
After the change: <notes, e.g. restart required>
Undo: bluevm-host rollback <txid printed after apply>
Plan: sha256:...
Apply these changes? [y/N]
```
File diffs come from `difflib.unified_diff`. Each change has a translated one-line summary; file content is shown verbatim.

### 3.7 JSON (format 1)

With `--json`, every command prints exactly one JSON object on stdout, and never prompts. Human text goes to stderr only with `--debug`. Output writes are best effort: `BrokenPipeError` and `EIO` are logged and ignored, so a closed terminal cannot abort a restore (SEC-03).

```json
{
  "format": 1, "tool": "bluevm-host", "version": "5.1.0", "command": "setup-vfio",
  "privileged": true, "dry_run": false,
  "plan": {
    "operation": "setup-vfio",
    "digest": "sha256:<64 hex>",
    "changes": [
      {"id": "file:/etc/modprobe.d/bluevm-vfio.conf", "kind": "file", "action": "create",
       "target": "/etc/modprobe.d/bluevm-vfio.conf",
       "params": {"sha256": "<hex>", "mode": 420, "owner": "root:root"},
       "summary": "<translated>", "diff": "<text>", "details": ["<root-only lines>"]}
    ],
    "notes": ["<translated>"], "warnings": ["<translated>"],
    "refusals": [{"code": "boot-vga", "message": "<translated>", "advice": "<translated>"}],
    "reboot_required": true, "complete_view": true, "backup_bytes": 222298112
  },
  "result": {"state": "applied", "txid": "20261221T101500Z-setup-vfio-0001",
             "messages": ["<translated>"], "manual_steps": []},
  "exit": 0
}
```

For `check`: `{"format":1, ..., "command":"check", "results":[{"id","status","title","detail","advice","action"}], "summary":{"status","text"}, "complete_view":bool, "exit":N}`. Codes, ids, states, paths and digests are never translated; a test with a fake translation function proves it (T-19). `complete_view` is false when an unprivileged run could not read root-only inputs.

### 3.8 Translation

Every user-visible string in the new modules goes through `_()` or `ngettext()` with named placeholders, and each translatable module is listed in `po/POTFILES` (enforced both ways by the registration test). These stay untranslated: the hook's messages (libvirt runs hooks with `LC_ALL=C` [F: 4.6]; `hugepagecmd.HOOK_CODE_TEXT` maps the codes to translated text for the CLI), the polkit policy (section 9.1), and file content written to the host.

### 3.9 What needs root

- Reading `/boot/loader/entries` (0700) [F: 2.5]: unprivileged runs fall back to `/proc/cmdline`, `/etc/kernel/cmdline` and `/etc/default/grub`.
- Listing `/boot/efi`: a default Fedora install mounts the vfat ESP with `umask=0077` (confirmed in H-4), so the UKI test of `boot_snapshot` needs root.
- Reading `/etc/libvirt` (probably 0700; H-5), the initramfs images (0600), running `lsinitrd`.
- `/proc/<pid>/fd/*` and `/proc/<pid>/exe` of other users' processes, `/proc/1/environ`.
- The hugepage ledgers (`/run/bluevm/hugepages`, 0700) and the transaction records (0600).
- Everything that changes the host.

What stays possible without root matters as much: `lstat` of a 0700 directory itself, and `lstat` and existence tests of a 0600 file in a readable directory (an initramfs image in the 0555 `/boot`, a lock file in `/run/bluevm`). Only listing, opening and following fail.

`check`, `history` (list), `hugepages status` and every `--dry-run` work unprivileged and say what they could not see (`complete_view=false` and an INFO line; check #2 adds its line to an OK result). The root-only paths are the constant `hostrun.ROOT_ONLY_PATHS`, defined completely in S1 from this list, each with its kind (`dir`, `file` or `link`), and used by the tests' denying HostFS (section 12.1).

---
## 4. Read-only inspection and `check`

### 4.1 `hostinspect.py` API (S2)

Snapshot classes are plain classes with `__slots__` and docstrings. In a function marked "root", a field that cannot be read is `None` and a `reason` says why. Root-only reads use the strict HostFS methods, which raise `PermissionError`. Lenient methods are never used for an operation that the kind of a `ROOT_ONLY_PATHS` entry denies: listing a `dir` entry or reading anything below it, reading a `file` entry, following a `link` entry. `lstat`, `exists` and `isdir` of a `dir` or `file` entry itself are allowed, because Fedora allows them (section 12.1; R1-tests-NF-F). The tests' denying HostFS turns a denied lenient use into a test failure (T-02).

| Function | Reads | Root | Returns |
|---|---|---|---|
| `cpu_vendor(hostfs)` | `/proc/cpuinfo` through `hostcheck.parse_cpu_vendor()` (S1) | no | `"amd"`, `"intel"` or `"other"` |
| `iommu_state(hostfs)` | `/sys/firmware/acpi/tables/{IVRS,DMAR}`, `/sys/kernel/iommu_groups/*` and `*/type`, `/sys/class/iommu/*` | no | `IOMMUState(vendor, firmware_table, table_present, group_count, domain_types, units)` |
| `kernel_cmdline(hostfs)`, `etc_cmdline(hostfs)`, `grub_cmdline(hostfs)`, `mkconfig_cmdline(hostfs)`, `parse_cmdline(text)` | `/proc/cmdline`; `/etc/kernel/cmdline`; `GRUB_CMDLINE_LINUX` in `/etc/default/grub`, and the fourth also `GRUB_CMDLINE_LINUX_DEFAULT`; quoted values, and `+=` in the shell file | no | list of args; the second and third give None when their file is missing |
| `boot_snapshot(env)` | `/run/ostree-booted`; `layout=` in `/etc/kernel/install.conf`; as root `/boot/efi/EFI/Linux/*.efi` (strict listing; unprivileged `uki` is None, a "needs root" note is added and root may only add the `uki` backend, which is a refusal); `GRUB_ENABLE_BLSCFG`, `GRUB_CMDLINE_LINUX`, `GRUB_DEFAULT` and `GRUB_SAVEDEFAULT` in `/etc/default/grub`; `/etc/kernel/cmdline`; `rpm -qf --qf '%{NAME}\n' /usr/bin/grubby` (one line for each owner, so that two names cannot run together); `/boot/vmlinuz-0-rescue-*` and `/boot/initramfs-0-rescue-*.img` (`lstat`, also unprivileged); as root, and only when rpm names the package `grubby` and the host is neither ostree nor sdubby: `grubby --info=ALL` and `--default-index`, and the `options` lines of `/boot/loader/entries/*.conf` (strict reads), because `grubby --info` prints the value of `$kernelopts` instead of its name when grubenv sets it | partly | `BootSnapshot(backend, reasons, entries, default_index, etc_kernel_cmdline, grub_cmdline_linux, kernels, rescue, uki, default_error, notes, complete, default_advice)`; `entries` has the order of `grubby --info=ALL`, which sorts by file name, so index 0 need not be the newest kernel (entries of an older machine id can come first): where the newest matters, compare versions, as `installed_kernels` does; `rescue` is `RescueEntry(kernel, image_exists, entry_id)` or None; `uki` is True, False or None (not determinable); `reasons`, `notes`, `complete`, `default_error` and `default_advice` are defined below the table |
| `parse_grubby_info(text)` | pure | n/a | `list[BootEntry(index, kernel, args, initrd, title, entry_id)]`; `args` holds every `root=`: grubby prints the first one on a line of its own and leaves another one in `args`. So the arguments of the last entry are those that grubby seeds `/etc/kernel/cmdline` from (section 6.1) |
| `installed_kernels(hostfs)` | kernels with both `/lib/modules/<kver>/modules.dep` and `/boot/vmlinuz-<kver>`; `lstat` of `/boot/initramfs-<kver>.img`, which works unprivileged (T-NF-02) | no | `list[KernelImage(kver, image, image_exists, size)]`, newest first by vmlinuz mtime, ties broken by version (T-26); rescue kernels excluded |
| `kernel_present(hostfs, kver)` | the same two files | no | bool; used to mark removed kernels "gone" (SEC-09) |
| `pci_devices(hostfs)` | `/sys/bus/pci/devices/*/{vendor,device,class,driver,iommu_group,boot_vga,modalias}`, `/sys/kernel/iommu_groups/<n>/devices/` | no | `dict[PCIAddress, detect.PCIDeviceInfo]` |
| `function_state(hostfs, address)` | the same files, `drm/` entries, `/dev/dri/<node>`, `driver/module` | no | `FunctionState(address, vendor_id, device_id, pci_class, driver, module, boot_vga, drm_nodes, dev_nodes, iommu_group, modalias)` |
| `drm_connectors(hostfs)` | `/sys/class/drm/card*-*/status`; the address from the target of the `/sys/class/drm/cardN` link, `.../<bdf>/drm/cardN` | no | `list[Connector(card, name, status, address)]` |
| `holders(env, dev_paths)` | `/proc/[0-9]*/fd/*` (strict readlink), `/proc/<pid>/comm` | yes | `list[Holder(pid, comm, path)]`, or None without root |
| `selinux_state(hostfs)` | `/sys/fs/selinux/enforce` | no | `"enforcing"` (`1`), `"permissive"` (`0`) or `"disabled"`, which only a missing file gives (`ENOENT`, as without selinuxfs). Any other read error or content gives `"enforcing"` and is logged, so no caller mistakes an unreadable state for a disabled one (R5-S-09) |
| `hook_exec_access(env)` | the exec check below, with `Q = "system_u:system_r:virtqemud_t:s0"` and `H = "system_u:object_r:virt_hook_t:s0"` | no | `AccessDecision(allowed, denied, permissive, domain, verified, unneeded)` or None (not determinable) |
| `secure_boot_state(hostfs)` | `SecureBoot-8be4df61-...` efivar (5 bytes), `/sys/kernel/security/lockdown` | no | `SecureBootState(enabled, lockdown)` |
| `container_state(env)` | `/run/.containerenv`, `/run/.toolboxenv`, `/.dockerenv`, `/run/systemd/container`; as root `container=` in `/proc/1/environ` | partly | `ContainerState(inside, evidence, notes)` (SEC-34); `notes` as in `BootSnapshot`: unprivileged "Needs root to check: the environment of process 1 in /proc/1/environ.", as root "Could not check ..." with the error (S2 review, N-03) |
| `package_managers(env)` | `/proc/[0-9]*/comm` and the `NSpid` line of `/proc/<pid>/status`; as root `/proc/<pid>/exe` | partly | `PackageManagers(busy, daemons, commands)`, each a `list[(pid, comm, exe)]`, matched by comm or by exe basename (SEC-15). `busy`: `dracut`, `kernel-install` and `grubby`, which work on boot files also outside an rpm transaction. `commands`: `dnf`, `dnf5`, `dnf-3`, `rpm` and `yum`. `daemons`: `packagekitd` and `dnf5daemon-serv`, which D-Bus starts in the background and which may stay resident while idle (S-NF-07, H-21). The last two never stop an operation, because the rpm lock decides about them (section 5.1). A process in a nested PID namespace, with more than one number in its `NSpid` line, belongs to a container and is in none of the lists. Mount namespaces are not compared: a systemd service with private mounts has one of its own too |
| `service_state(env, unit)` | `systemctl is-enabled`, `is-active` (read-only) | no | `(enabled, active)` |
| `libvirt_version(env)`, `libvirt_packages(env)` | `virtqemud --version` (fallback `libvirtd`), `rpm -q libvirt-daemon-kvm libvirt-daemon-config-network edk2-ovmf swtpm-tools` | no | version tuple or None; name → installed |
| `libvirt_group(env)` | `env.nss`: members of `libvirt`, groups of the requesting uid | no | `(group_exists, user_in_group)` |
| `boot_time(hostfs)` | `btime` in `/proc/stat` | no | epoch seconds |

**What `boot_snapshot` could not do** (R7-T-02, R7-T-03, R7-H-07). These fields say it, each for its own reader:
- `reasons`: the codes of check #3 that apply, in the order `ostree`, `sdubby`, `uki`, `kernelopts`, `no-bls`, `no-grubby`, `not-rpm`. `backend` is the first one, or `grubby-bls` without any. `no-bls` needs a `GRUB_ENABLE_BLSCFG` with another value than `true`, or an `/etc/default/grub` that a shell cannot read either. Without that line, GRUB uses the BLS entries on Fedora 45.
- `notes`: translated sentences for check #3. First the facts that could still add a reason: "Needs root to check: ..." for the unified kernel images and for the boot entries when unprivileged, "Could not check ..." with the error when root cannot read them either; `complete` is False when there is one. Then, with `GRUB_SAVEDEFAULT=true` and `GRUB_DEFAULT=saved`, that an entry started by hand in the boot menu becomes the default entry.
- `default_error`: None when `default_index` is set, and `default_index` is set only when it names one of `entries` and GRUB starts that entry. Otherwise it says why, for the `%(reason)s` of check #5 and of `default-entry-unknown` (section 6.2):
  - unprivileged: "needs root";
  - as root, `grubby --info=ALL` fails (a non-zero exit status, or a timeout, which says that the call did not finish in time): that call with its error text; `entries` is None too;
  - as root, `GRUB_DEFAULT` in `/etc/default/grub` is not `saved`, or it is not set, and then GRUB starts the first entry: that value. When the file cannot be read, it says that. `grubby --default-index` still answers from the saved entry there, so it is not asked;
  - as root, `grubby --default-index` fails or prints no index: that call with its error text or its output;
  - as root, it prints an empty line with exit status 0, as it does when the saved default names no entry, for example after its kernel was removed: that text. GRUB starts the first entry then;
  - as root, the index is not one that `--info=ALL` lists: "index N names no entry";
  - as root, grubby was not run: it is missing or not trusted, or the codes `ostree`, `sdubby` or `not-rpm` say that its entries are not those of this host. setup-iommu and setup-vfio refuse such a host as `backend`, so only check #5 shows this text.
  It says nothing about the backend, so check #3 does not read it.
- `default_advice`: how the user repairs `/etc/default/grub` when that file is why `default_index` is None, else None. grubby answers and exits 0 then, so its calls do not show the reason, and check #5 and `default-entry-unknown` give this advice in place of them (section 19.8, V-01). For a `GRUB_DEFAULT` that is not `saved` or not set: "Set GRUB_DEFAULT=saved in %(path)s, and check that GRUB_CMDLINE_LINUX there has all kernel parameters that you need, because the next command writes those of every boot entry anew from this file. Then run 'sudo grub2-mkconfig -o /etc/grub2.cfg'." For a file that cannot be read: "Repair %(path)s: a shell cannot read it."

Memory, hugepage pools and hugetlbfs mounts are read by `qemuhook.read_meminfo(reader)`, `read_pools(reader)` and `hugetlbfs_mounts(reader)`, the same functions the hook uses; `HostFS` satisfies the reader protocol (`exists`, `read_text`, `listdir`, `resolve`). The host inventory for the guard is `qemuhook.host_inventory(reader)` (section 7.7).

**SELinux access query** (`hostrun.SelinuxfsAccess`, the production `env.selinux_access` and `env.selinux_create`, SEC-05). It does not need the python3-libselinux binding:
1. Map the class and permissions through `/sys/fs/selinux/class/<class>/index` and `/sys/fs/selinux/class/<class>/perms/<perm>`.
2. `access`: open `/sys/fs/selinux/access` read-write, write `"<scon> <tcon> <class index>"`, read back `"allowed decided auditallow auditdeny seqno flags"` (hex).
3. `permissive` is bit 0 of `flags` (`SELINUX_AVD_FLAGS_PERMISSIVE`).
4. `create`: open `/sys/fs/selinux/create` read-write, write `"<scon> <tcon> <class index>"`, read back the context a new object of that class gets (NUL-terminated). For class `process` this is the domain an exec enters.
5. Any error (no selinuxfs, SELinux disabled, no `compute_av` or `compute_create` permission, unknown class) returns None. `hook_exec_access` then returns None, which check #9 reports as not determinable and `install-hooks` handles by the last outcome of step 4 of the exec check below (S-R3-01, R4-S-08).
This is a policy query, not a change: nothing is loaded or toggled. It is tripwired like every other production seam.

**The exec check** (`hook_exec_access`, S-NF-06). Allowing `execute` alone does not prove that libvirt can run the hook: an exec that stays in the caller's domain also needs `execute_no_trans`.
1. `D = env.selinux_create(Q, H, "process")`, the domain that exec of a `virt_hook_t` file enters from `virtqemud_t`. None gives None.
2. `D` has the type `virtqemud_t` (no transition, as in the F45 policy [F: 4.10]): `env.selinux_access(Q, H, "file", ("execute", "execute_no_trans", "read", "open", "getattr"))` must allow all.
3. Otherwise (a transition, R1-SEC-NF-01) all of these must be allowed: `file` `execute`, `read`, `open` and `getattr` from `Q` on `H` (libvirt stats the `qemu.d` entries in `Q`, and the kernel opens the script with the caller's credentials before it computes the transition); `process` `transition` from `Q` to `D`; `file` `entrypoint`, `read`, `open` and `getattr` from `D` on `H`; and `fd` `use` and `fifo_file` `read` and `write` from `D` on `Q` (libvirt passes the domain XML on a stdin pipe and reads stderr from another, both created in `Q`; at a transition the kernel replaces every inherited descriptor that `D` may not use with the null device, so the hook would read no XML and lose its messages).
4. `allowed` is true when every required permission is allowed; `denied` lists the others as `"<class>:<perm>"`; `permissive` is true when every denied permission belongs to a source domain whose decision has the permissive flag; `domain` is the type of `D`. `verified` is true only when `D` has the type `virtqemud_t` (step 2). In a separate domain the hook also needs the Python interpreter and its libraries, the sysfs and procfs reads, the pool writes and `/run/bluevm`, which no targeted query can prove, so `verified` false means "not verified", whatever `allowed` says. Any None answer makes the whole result None. `unneeded` is `["file:map"]` when `D` may not map `H`, else empty. It is asked for in a query of its own, whose missing answer changes nothing either, and it is reported but never required: Fedora 45 denies it, and the kernel never asked for it when it started the hook script in the VM trial, so requiring it could only refuse a policy that allows the rest. The outcomes, in this order, used by check #9 (section 4.2) and the refusals of `install-hooks` (section 6.3; R1-SEC-NF-01):
   - a denied permission whose source domain is enforcing (`allowed` false, `permissive` false): `selinux-hook-denied`;
   - otherwise `verified` false: `selinux-hook-unverified`, with no denial and also when every denial comes from a permissive domain. `virtqemud_t` is permissive on F45 [F: 4.10], so a transition whose only denial is `Q`'s `file:getattr` gives `allowed` false, `permissive` true and `verified` false, and is refused like the all-allowed transition;
   - `verified` true and `allowed` true: the hook may be installed;
   - `verified` true with only permissive denials: the hook may be installed and runs only because `virtqemud_t` is permissive, which check #9 warns about;
   - no decision (`hook_exec_access` returns None: no selinuxfs, a failed query, or a class or permission the loaded policy does not define): `selinux-hook-unverified` when `selinux_state()` is `"enforcing"` or `"permissive"` (an unreadable enforce file counts as `"enforcing"`, R5-S-09), because a policy is loaded whose decision bluevm-host could not read; no SELinux refusal when it is `"disabled"`, because no policy is loaded. Check #9 reports this case as INFO (S-R3-01).

### 4.2 Setup checks

`check` runs the providers in `hostcli.CHECK_PROVIDERS`, in this order. Each provider is `check_<name>(env, conn) -> list[CheckResult]`; `conn` is None with `--setup-only` or when libvirt is unreachable. Each result is `hostcheck.CheckResult(check_id, status, title, detail, advice, action=None, note=False)`, where `action` names the bluevm-host command that fixes it. An unexpected exception becomes a WARNING, as `hostcheck._run_check` already does; a check that needs root reports INFO "Needs root to check: ...".

`note=True` marks an INFO that is a complete answer, a fact that needs nothing. `summarize()` counts every other INFO as a check that could not be completed and names it by its title, so a run whose results are OK or notes ends with "No problems found." (S2 review, V-04). A result that says "Needs root", "could not" or that something is not known is never a note. In S2 the notes are SELinux permissive or disabled (#12), the libvirt group (#14), the ignored `amd_iommu=on` (#4) and, as root, `GRUB_SAVEDEFAULT=true` (#3); of the later slices, S3 marks check #1 without history and S7 the INFO of check #6.

| # | Check id | Provider (slice) | Results |
|---|---|---|---|
| 1 | `setup-transactions` | `txncmd` (S3) | ERROR "Unfinished change %(txid)s (%(operation)s, %(state)s)" per open record, advice `sudo bluevm-host rollback %(txid)s`, or `... --abandon` after a manual repair, `action="rollback"` (SEC-08). ERROR "Unreadable record %(txid)s" per `invalid` record, advice `sudo bluevm-host rollback %(txid)s --abandon`. WARNING "Restart to apply %(operation)s" for a restart-pending `applied` record, and "Restart to apply the rollback of %(txid)s (%(operation)s)" for a restart-pending `rolled-back` one, each entry that `txn.restart_pending()` returns (section 5.6; R5-S-01, R6-T-01). INFO "%(txid)s stopped before it changed anything" for `interrupted`, and "The record of %(txid)s is missing" for `lost` (section 5.6). INFO, a note, without history; OK otherwise. Unprivileged it reads the 0644 journal, and the detail says that after a crash the journal can lag one state behind its record, or still list as `applying` a transaction that stopped before its record existed, until the next changing command reconciles it (section 5.6); as root it reads `store.entries()`, the records themselves plus the journal-only `interrupted` and `lost` entries (section 5.6), so a crash between a record write and its journal write never hides an open record (S-NF-03), and once `reconcile()` has run, root and unprivileged runs list the same `interrupted` and `lost` txids (R1-tests-NF-D). |
| 2 | `container` | `setupcheck` (S2) | ERROR "bluevm-host is running inside a container (%(evidence)s); run it on the host". OK otherwise, with the `notes` of `container_state`: unprivileged the detail adds "Needs root to check: ..." for `/proc/1/environ`, and the result stays OK, because the marker files are world-readable (S2 review, N-03). |
| 3 | `boot-backend` | `setupcheck` (S2) | OK "GRUB with BLS entries managed by grubby". WARNING with reason code `ostree`, `sdubby`, `uki`, `kernelopts` (root), `no-bls`, `no-grubby` or `not-rpm`: bluevm-host cannot change kernel parameters or the initramfs here; use the distribution's tool. INFO without a reason code but with `notes` (section 4.1): the OK text and one line per note, unprivileged always the two "Needs root to check: ..." lines; it is a note itself when the snapshot is `complete`, as with `GRUB_SAVEDEFAULT=true` on a host that root could check. A WARNING lists the notes too. The check reads `reasons` and `notes`, never `default_error`: a default entry that cannot be read is no statement about the backend (R7-T-02). |
| 4 | `iommu-params` | `setupcheck` (S2) | The rules of setup-iommu's planner, read-only; section 6.1 defines the places, the files and what turns VT-d on (S2 review, V-01 to V-03). With IOMMU groups: OK, "No kernel parameter is needed" on AMD, and the detail reports the default domain type of the groups (`identity` = passthrough, `DMA-FQ`/`DMA` = translated). Without groups, by what the planner does: `cpu-unsupported`: ERROR. `firmware-iommu-off`: ERROR, AMD without IVRS (enable the IOMMU in the firmware; "Auto" may not be enough) or Intel without DMAR (enable VT-d). `iommu-inactive`: ERROR "The firmware provides an IOMMU, but the kernel did not turn it on", advice to read the kernel messages. Changes: ERROR, advice `sudo bluevm-host setup-iommu` and a restart, `action="setup-iommu"`; no other state has that action. The check offers it exactly when an unprivileged plan has changes and no refusal, apart from the general refusals `container` and `open-transaction`, which checks #1 and #2 report. "Restart pending": WARNING "Restart to apply"; unless root knows that the default boot entry has the setting, the advice also names what to do when the IOMMU stays off after the restart. `entries-differ` in place of "restart pending" (root): ERROR "a restart does not apply the configured kernel parameters" that lists the places and the default boot entry with their settings, and the grubby command. `existing-value`, `duplicate-args` and `entries-differ` from the places: ERROR that lists the places with their settings, and the grubby command of section 6.1. As root, a setting that the command covers and that only boot entries have gets one more line in the list, for example "boot entries: intel_iommu=igfx_off", also in the list of `entries-differ` in place of "restart pending". A removal that would leave `GRUB_CMDLINE_LINUX` without an argument (section 6.1): ERROR that says so, and the same grubby command. When `GRUB_CMDLINE_LINUX` is no place and `/proc/cmdline` or `/etc/kernel/cmdline` has an argument that setup-iommu adds, the detail of every state, OK included, says that a later grub2-mkconfig writes the boot entries without it; not when `GRUB_CMDLINE_LINUX_DEFAULT` has it, which grub2-mkconfig writes too and grubby never changes, and not when `BootSnapshot.reasons` is not empty. When `BootSnapshot.reasons` is not empty (`backend`), the status stays, but there is no action and no grubby command [F: 2.6]: the advice says which argument to set or remove "with the tool of the distribution", then to restart. The refusals that come only from the boot entries (`entry-value`, and `duplicate-args` or `entries-differ` in an entry) are setup-iommu's own, so root and unprivileged runs offer the same action. No text says that an argument turns the IOMMU off when `/proc/cmdline` does not have it. AMD with `amd_iommu=on` in any place: also an INFO, a note, that it is not a valid value and is ignored. |
| 5 | `gpu-binding:<addr>` | `vfio` (S5) | Per NVIDIA display slot: per-function address, class, IDs, driver, DRM nodes and `/dev/dri` entries; as root the holders. OK when every function is on `vfio-pci`. A function on another driver, or on none, blocks every start of a blueVM VM that uses the slot, because the profile's GPU hostdevs use `managed='no'` (O-W17) and libvirt refuses the start until every function is on vfio-pci (section 8). While a setup-vfio or remove-vfio record is open or invalid (check #1), the files and images may be half changed, so such a function gives the ERROR "%(bdf)s is not on vfio-pci while %(txid)s is unfinished" with check #1's advice, never "Restart to apply" or a cause (R5-S-01): for an open record with `action="rollback"`, and for an invalid one with check #1's `--abandon` advice and no action, because only `--abandon` accepts an invalid record (section 5.5; R6-T-05). Unprivileged, these states come from the journal, which can lag one state behind its record after a crash (section 5.6), so the detail carries check #1's lag note and the advice adds "Run 'sudo bluevm-host check' first: it reads the record itself." (R6-H-06). Otherwise, without configuration it is an ERROR with `action="setup-vfio"`. With the configuration, the setup-vfio or remove-vfio record that changed the host last decides, which `txn.latest_change()` returns (section 5.6): the record with the latest `applied_at`, `rolled_back_at` or `abandoned_at`, not the newest txid, because records are rolled back in reverse creation order (as root the records, unprivileged their journal entries; R6-H-01, R6-T-01). Check #5 leaves `rolled-back` setup-vfio records out of that choice: when the plan created a configuration file, its rollback removed it, and otherwise, as after a re-run, the rollback restored only images and left the configuration that an earlier record put in place. When that record put the configuration in place, as an `applied` setup-vfio or a `rolled-back` remove-vfio does, and is restart-pending (section 5.6), it is the WARNING "Restart to apply" (R5-S-01). Otherwise it is the ERROR "Early binding did not take effect for %(bdf)s (driver: %(driver)s)", never "Restart to apply" (R4-S-01, R4-tests-NF-04). The ERROR's detail names the first cause it finds, and the advice follows the cause: `vfio_pci` in a `module_blacklist=` of `/proc/cmdline` (the escape of H-9), a `BOOT_IMAGE=` on `/proc/cmdline` whose file name, the part after its last `/`, starts with `vmlinuz-0-rescue-` (the rescue entry; that GRUB passes the image path there is an inference, since [F: 2.3] only says that `20-grub.install` drops `BOOT_IMAGE=` from `/proc/cmdline`; C.5 and H-9 confirm it and record the exact value, R5-S-10), or a running kernel (`/proc/sys/kernel/osrelease`, what `uname -r` prints) that is the recorded fallback kernel gives "Restart into the default boot entry", unless the default boot entry has the same cause (R5-S-04). Root reads the default entry and its arguments (`boot_snapshot`, section 4.1): a default entry whose `module_blacklist=` names `vfio_pci` gives "The default boot entry blacklists vfio_pci; remove vfio_pci from its module_blacklist= argument"; a default rescue entry gives "The default boot entry is the rescue entry, which keeps the host driver; make a normal kernel entry the default boot entry"; and a default entry that starts the recorded fallback kernel gives "The default boot entry starts the fallback kernel %(kver)s. Run 'sudo bluevm-host setup-vfio' again from a boot of that entry, which then rebuilds its image with early binding, and restart" with `action="setup-vfio"` (section 6.2). Unprivileged, where the default entry cannot be read, the restart advice adds "If the default boot entry starts this boot again, run 'sudo bluevm-host check' for the reason." As root, a default entry that cannot be read (`default_index` None with its reason, section 4.1) adds "The default boot entry could not be read (%(reason)s); check 'sudo grubby --default-index'.", with `default_advice` in place of that hint when it is set, and setup-vfio refuses `default-entry-unknown` there (section 6.2; R6-H-02). As root, a running kernel whose image lacks the configuration (lsinitrd) gives "Run 'sudo bluevm-host setup-vfio', then restart" with `action="setup-vfio"`; when it finds none, the advice is the H-8 diagnostics (`lspci -nnk -s <slot>` and `journalctl -k -b \| grep -i vfio`), and unprivileged, where lsinitrd cannot run, it adds "Run 'sudo bluevm-host check' to test the running kernel's initramfs image." (R5-tests-F-06). An advice to run setup-vfio first names any other open or invalid record, because setup-vfio is refused until it is finished (section 5.5). When no record shows when the configuration was put in place, because `txn.latest_change()` finds no setup-vfio or remove-vfio record (for example after `/var/lib/bluevm` was lost) or the one it finds did not put the configuration in place (an `abandoned` record after a manual repair, or a removal after which the files were written again by hand), the detail also says "No record shows when the configuration was written; if that was after the last restart, restart first." (R6-H-05, R6-T-09); no file time is compared, so no test depends on the wall clock (section 12.2). WARNING when an image other than the recorded fallback lacks the configuration (root). WARNING, as root and whatever the binding, when the configuration is present and the default boot entry blacklists `vfio_pci`, is the rescue entry or starts the recorded fallback kernel: "After a normal restart %(bdf)s stays with its host driver.", with the matching text and advice above (R5-S-04); without configuration the ERROR with `action="setup-vfio"` already says so, and this WARNING is not added (R6-T-07). When early binding is configured, the fallback comes from the newest applied setup-vfio record through the journal (section 6.2); without such a record, an installed rescue image is the fallback: INFO "%(kver)s is the fallback kernel: it keeps the host driver until a kernel update removes it" (or "The rescue entry is the fallback"); WARNING "No boot entry without early binding remains" when the record has no fallback, or its fallback kernel or rescue image is no longer installed, with the SSH and motherboard-output advice below (S-NF-05). ERROR when the slot is `boot_vga=1`: make the integrated graphics the primary display in the firmware; if early binding is configured, also the tested escape (after H-9) or, until then, "keep the monitor on the motherboard output and keep another way to log in, such as SSH" (SEC-21). |
| 6 | `host-devices` | `hooks` (S7) | INFO, a note: the host storage and host keyboard devices from `qemuhook.host_inventory()` with their reasons (for example "0000:02:00.0 NVMe: /, /boot, /boot/efi, swap"). WARNING when the inventory has errors: "The hook refuses VM devices it cannot classify: %(errors)s". |
| 7 | `domain-guard:<name>` | `hooks` (S7) | Needs `conn`. For each defined domain with the blueVM marker: parse its inactive XML with `qemuhook.parse_domain()`; ask libvirt for the path of each volume source in `domain.volume_sources` (`conn.storagePoolLookupByName(pool).storageVolLookupByName(volume).path()`, under `env.call_with_deadline`) and add a path that starts with `/dev/` to the block sources with the origin `disk volume`, which the hook cannot do (section 7.7; R6-H-03); then run `classify_sources()` and `guard_domain()` against the inventory and function states. One result per domain, with the worst status of these lines. WARNING "%(name)s uses the volume %(volume)s of pool %(pool)s, which check could not look up; the hook does not check volumes" for a volume whose lookup fails. ERROR with the guard message and advice when the guard refuses. ERROR "libvirt refuses to start %(name)s until %(bdf)s is on vfio-pci (driver: %(driver)s)" for a PCI `hostdev` or `interface type='hostdev'` that the guard does not refuse, that does not say `managed='yes'` and whose function is on another driver or on none; for a GPU function the detail points to the `gpu-binding` result (O-W17, R4-S-06). This ERROR does not cover an `nvme` disk source: with `managed='no'` libvirt does not detach the controller (section 7.3 step 7), but the facts here do not establish whether libvirt refuses the start of an unmanaged NVMe controller that a host driver holds, as it does for a PCI hostdev, or the start fails later, and the reference host has no NVMe controller without host storage to test it on (H-10); a controller that holds host storage is refused by the guard (`host-storage`) (R5-S-06, R6-H-04). WARNING, whatever driver the card has, for a PCI device in the slot of a display function whose element says `managed='yes'` (a domain defined before wizard slice W0, or edited by hand): "%(name)s passes %(bdf)s with managed='yes', so when the VM starts while early binding is not active, for example after an escape or fallback boot or after remove-vfio and a restart, libvirt can take it from its host driver. Set managed='no' on the VM's GPU hostdevs, as current blueVM profiles do ('virsh edit %(name)s')." Whether the hook's guard refuses such a start before libvirt's detach depends on the order that H-10 records; without the hook nothing refuses it [F: 3.1] (section 8 item 2, R4-S-03, R5-tests-F-05). Otherwise OK "Passes the hook's guard" (R4-tests-NF-03). |
| 8 | `hook` | `hooks` (S7) | OK when installed, current (same sha256 as the packaged `qemuhook.py`), root-owned, mode 0755, label equal to the policy default (`restorecon -n -v` prints nothing). WARNING when missing or outdated; the detail shows the installed and packaged `bluevm-hook-format` and sha256 (SEC-20); advice `bluevm-host install-hooks`, `action="install-hooks"` (T-NF-10). ERROR for a foreign file at that path, a non-executable blueVM file, or executable `.bluevm-*` strays in `qemu.d` (libvirt runs them; advice `bluevm-host remove-hooks` then `install-hooks`, SEC-13). WARNING when `/run/bluevm` or `/run/bluevm/hugepages` has the wrong type, owner or mode. INFO "needs root" when `/etc/libvirt` cannot be read. |
| 9 | `selinux-hooks` | `hooks` (S7) | From `hook_exec_access()` (the exec check of section 4.1). OK when it is allowed and verified; the detail names the exec domain. INFO when it is allowed but not verified (`verified` false: the exec would enter a separate domain): "libvirt would run the hook in the SELinux domain %(domain)s, not virtqemud_t; bluevm-host cannot verify that the hook works there", and with a blueVM hook installed also "If VM starts fail with a blueVM hook error, run 'sudo bluevm-host remove-hooks'." (R1-SEC-NF-01). WARNING when a required permission is denied but the denying domain is permissive: "The hook only runs because the SELinux domain of libvirt is permissive; a policy update can stop every VM start while the hook is installed."; with `verified` false (a transition whose only denials are permissive) the detail also carries the INFO's not-verified text and, with a blueVM hook installed, its `remove-hooks` line (R1-SEC-NF-01). ERROR when a required permission is denied in an enforcing domain and a blueVM hook is installed: "libvirt cannot run hooks; every VM start fails while /etc/libvirt/hooks/qemu.d/bluevm exists", advice `sudo bluevm-host remove-hooks`. WARNING for the same denial without a blueVM hook: "The loaded SELinux policy does not let libvirt run hooks, so 'bluevm-host install-hooks' refuses (selinux-hook-denied)." (R5-S-pre). Unprivileged, where `/etc/libvirt` cannot be read (H-5), check #9 cannot see whether a blueVM hook is installed: it prints the lines meant for an installed hook, and the same denial gives this WARNING with the line "If /etc/libvirt/hooks/qemu.d/bluevm exists, every VM start fails; run 'sudo bluevm-host check' to see whether it does." (R6-T-10). INFO when not determinable (`install-hooks` then refuses `selinux-hook-unverified` unless SELinux is disabled, section 4.1 step 4), with a blueVM hook installed and SELinux not disabled also the `remove-hooks` line above (R4-tests-NF-08). Never advises a boolean or permissive mode. |
| 10 | `hugetlbfs` | `hugepagecmd` (S8) | OK when a hugetlbfs mount exists for the default page size; otherwise ERROR with advice to enable `dev-hugepages.mount`. |
| 11 | `hugepages-capacity` | `hugepagecmd` (S8) | `qemuhook.capacity()` for the default (24 GiB) and balanced (16 GiB) profiles, using each defined blueVM domain's XML when `conn` exists, else the profile sizes plus `QEMU_OVERHEAD_KIB`. WARNING with the numbers and floors when a start would be refused (`host-too-small`, `low-memory`), and WARNING when the host would keep less than `plan.HOST_RECOMMENDED_GIB` (SEC-07). As root the detail lists the ledgers, read without `hugepages.lock` (the hook-lock rule, section 2); unprivileged it says "needs root". `nr_overcommit_hugepages > 0` is INFO. |
| 12 | `selinux` | `setupcheck` (S2) | OK when enforcing; INFO, a note, when permissive or disabled: "blueVM does not need SELinux to be permissive". Never advises changing the mode or a boolean. |
| 13 | `secure-boot` | `setupcheck` (S2) | OK or INFO with the Secure Boot state and lockdown mode. Never advises disabling either. |
| 14 | `libvirt-service` | `setupcheck` (S2) | Missing packages: ERROR with `sudo dnf install libvirt-daemon-kvm libvirt-daemon-config-network edk2-ovmf swtpm-tools`. `virtqemud.socket` not enabled: WARNING `sudo systemctl enable --now virtqemud.socket`. Requesting user not in `libvirt`: INFO, a note, "Members of the libvirt group manage system VMs without a password, including giving VMs host disks and devices; treat it like administrator rights. Without it, virt-manager asks for the administrator password when it connects." with the `usermod` command (SEC-27). libvirt older than 6.5.0: ERROR (no `qemu.d`). |
| 15 | `tools` | `setupcheck` (S2) | WARNING when `grubby`, `dracut`, `lsinitrd`, `modprobe`, `restorecon`, `systemctl` or `rpm` is missing or not trusted; the detail names the commands they disable. |

### 4.3 Changes to `virtinst/bluevm/hostcheck.py` (S1)

- `advice_text(result)` returns `_("How to fix: %s") % result.advice`, or None. The msgid is unchanged; `virtManager/bluevm/hostcheck.py._advice_text` delegates to it.
- `parse_cpu_vendor(text)`: `AuthenticAMD` and `HygonGenuine` give `"amd"`, `GenuineIntel` gives `"intel"`, anything else `"other"`.
- `_iommu_advice(vendor=None)`:
  - Intel: "Enable VT-d in the firmware settings. If the IOMMU stays off, run \"bluevm-host setup-iommu\" to add the kernel parameter intel_iommu=on."
  - AMD: "Enable the IOMMU (AMD-Vi) in the firmware settings; \"Auto\" may not be enough. AMD systems need no kernel parameter for the IOMMU."
  - None: "Enable VT-d (Intel) or AMD-Vi (AMD) in the firmware settings. On Intel systems, \"bluevm-host setup-iommu\" adds the kernel parameter intel_iommu=on."
  `_check_iommu(ctx)` takes the vendor from `/proc/cpuinfo` through `ctx.hostfs` when set, else from the caps `<host><cpu><vendor>`. `_check_gpu_iommu` keeps the generic text. The existing assertions (tests/test_bluevm_hostcheck.py around lines 666, 673 and 691) still hold, because those fixtures are Intel or vendor-unknown; a new test asserts the AMD advice never contains `amd_iommu`. These texts name `bluevm-host setup-iommu` without knowing the boot backend, on purpose: the Host Check page also runs without root and without the setup checks. On a host whose boot setup bluevm-host cannot change, setup-iommu refuses with `backend`, and checks #3 and #4 say what to do instead.
- `CheckResult.__init__(..., advice=None, action=None)` gains `self.action`. No caller changes.
- `CheckResult.__init__(..., action=None, note=False)` gains `self.note` (added with S2; S2 review, V-04): True for a `STATUS_INFO` result that is a complete answer. `summarize()` does not count a note as a check that could not be completed, so results that are OK or notes give `STATUS_OK` and "No problems found." The default keeps the meaning of every INFO without the argument. S3 passes `note=True` for check #1 without history and S7 for the INFO of check #6 (section 4.2). The JSON of `check` (section 3.7) does not carry it, because its `summary` is computed with it; S10 is the first consumer that needs the field (section 9.3).
- The nested-virtualization advice is not changed (O-15).

### 4.4 Flow of `check`

1. `env` is injected or `HostEnv()`.
2. Unless `--setup-only`: `conn = env.call_with_deadline(env.connect, LIBVIRT_DEADLINE_SECONDS)` inside try/except. On failure (libvirt missing or stopped, or `LibvirtTimeout`), `host_results` is one `CheckResult("libvirt", ERROR, _("libvirt connection"), <error>, <advice to install or enable libvirt>)` and `conn` is None. For a `LibvirtTimeout` the advice is "libvirt is busy; a VM may be starting. Try again later." instead: libvirt is installed and running then. Otherwise `host_results = env.call_with_deadline(lambda: hostcheck.run_host_checks(conn, hostfs=env.hostfs), LIBVIRT_DEADLINE_SECONDS)`; a timeout there gives the same ERROR and drops `conn` (section 2, bounded waits). The connection is always the local `qemu:///system`, so the local HostFS describes the same host (T-21).
3. `setup_results`: each provider in `CHECK_PROVIDERS` with `(env, conn)`; the providers that use `conn` (checks 7 and 11) wrap their libvirt calls in `env.call_with_deadline` and report a timeout like an unreachable libvirt.
4. Print every result and the summary. Exit 5 on any ERROR, 4 on any WARNING, else 0.

`check` never changes the host; the read-only matrix test (section 12.5) proves it. In tests `env.connect` returns a test-driver connection opened from `tests/data/testdriver/bluevm-ref.xml`, and `env.hostfs` points at `SysfsBuilder.reference_host()`, which describes the same machine (T-20). The GUI calls `check --setup-only --json` and merges the result with its own host checks.

---
## 5. The change framework

### 5.1 Runner (`hostrun.py`, S1)

```python
class CommandResult:        # __slots__ argv, returncode, stdout, stderr, duration
class CommandError(Exception):        # .result: CommandResult
class CommandTimeout(CommandError):   # raised after the process group was killed; says so
class ToolMissing(Exception): ...
class HostChangeOutsideStep(Exception): ...
HostAccessForbidden = hostfs.HostAccessForbidden   # tripwire; a RuntimeError (T-NF-07)
class Cancelled(Exception): ...                # raised only at safe points
class LibvirtTimeout(Exception): ...           # call_with_deadline expired (section 2)
LIBVIRT_DEADLINE_SECONDS = 60

TOOL_DIRS = ("/usr/bin", "/usr/sbin")
TOOLS = frozenset(["grubby", "dracut", "lsinitrd", "modprobe", "systemctl", "restorecon",
                   "rpm", "virtqemud", "libvirtd"])
HOOK_PATH = "/etc/libvirt/hooks/qemu.d/bluevm"
TIMEOUTS = {"dracut": 900, "lsinitrd": 120, "systemctl": 150, "grubby": 60, "hook": 30}  # default 60
OUTPUT_CAP = 4 << 20
FIXED_ENV = {"PATH": "/usr/sbin:/usr/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}

def resolve_tool(env, name):
    """Host path of a trusted tool or ToolMissing. name must be in TOOLS. The answer is a directory
    of TOOL_DIRS with its links resolved inside env.root (Fedora's /usr/sbin -> bin) plus the
    tool's own name, never the target of the tool: restorecon and modprobe are links to setfiles
    and kmod, which decide by argv[0] what they do. The target must be a regular executable file
    owned by env.trusted_uid, not group/world-writable, and every directory that these links pass
    through, the first and the last one included, must have the same property (HostFS.walk())."""

def resolve_hook(env):
    """HOOK_PATH when it is a regular file owned by env.trusted_uid with mode exactly 0755 in
    trusted directories, else None. Used only for the install-hooks self-test."""

class Runner:
    def __init__(self, env): ...
    def touches_real_host(self):
        return _resolves_to_host_root(self.env.root)      # RealRunner adds: popen is None
    def run(self, argv, mutating=False, input_bytes=None, timeout=None, check=True):
        """Template method; subclasses override only _execute() (RealRunner also
        touches_real_host())."""
        argv = list(argv)
        if tripwire_armed() and self.touches_real_host():  # first: before any host access
            raise HostAccessForbidden("Runner")
        self._authorize(argv, mutating)                    # 1-3 below
        if mutating:
            self.env.before_mutating_call(argv)            # re-scan of `busy` (below)
        result = self._execute(argv, input_bytes, timeout or TIMEOUTS.get(_kind(argv), 60))
        self.env.log_command(result)                       # transaction log, best effort
        if check and result.returncode != 0:
            raise CommandError(result)
        return result
```

`_authorize()`:
1. `argv` is a non-empty list of `str` without NUL bytes.
2. `argv[0]` equals `resolve_tool(env, basename)` for a basename in `TOOLS`, or `argv == [resolve_hook(env), "--self-test"]` with `mutating=False` (the only allowed non-tool argv, T-01/SEC-25). So a program runs under the name of the tool, `/usr/bin/restorecon` and never `/usr/bin/setfiles`: under its target's name setfiles prints its usage and kmod refuses `-R`. Anything else raises `ToolMissing`. `setenforce`, `setsebool`, `chcon`, `semanage`, `mokutil`, `grub2-mkconfig`, `driverctl`, `systemd-run` and `sh` are not in `TOOLS`; a test asserts it (T-19).
3. The step rule: `mutating=True` while `env.active_step is None` raises `HostChangeOutsideStep`, except `argv == [restorecon, d]` for `d` in `STORE_LABEL_DIRS` (bookkeeping, section 2).

`RealRunner(env, popen=None)` (T-NF-01):
- `popen=None` means the production spawn: `_execute()` looks up `subprocess.Popen` at call time, so the isolation fixture's in-place wrapping (section 12.1) also covers it. Tests pass a recording `popen`.
- The constructor raises `HostAccessForbidden` while the tripwire is armed and either `popen` is None or `env.root` resolves to `/`. Nothing runs before that check: no tool lookup, no stat of the real `/usr/bin`.
- `touches_real_host()` is true when `env.root` resolves to `/` or `popen` is None.
- `_execute()` calls `popen(argv, shell=False, close_fds=True, pass_fds=env.inherit_fds, cwd="/", stdin=PIPE or DEVNULL, stdout=PIPE, stderr=PIPE, env=FIXED_ENV, start_new_session=True)` and `communicate(input, timeout)`. Output is decoded as UTF-8 with `errors="replace"` and truncated to `OUTPUT_CAP` each.
- On timeout: `os.killpg(pid, SIGTERM)`, wait 10 s, `os.killpg(pid, SIGKILL)`, reap, raise `CommandTimeout`. A running command is never killed for any other reason.

`FakeRunner(env, handlers=None)` (tests) overrides only `_execute()`: it dispatches on the basename of `argv[0]` to simulators that act on the fake root. The handlers default to one instance per entry of `bluevm_fakes.SIMULATORS` (section 12.2); `handlers` overrides single names; a tool without a handler fails the test with an `AssertionError` naming it. It keeps the base `touches_real_host()`, so a FakeRunner over root `/` is refused too. Because the template is shared, every rule above runs in every test (T-01).

Read-only calls: `grubby --info=ALL`, `grubby --default-index`, `rpm -q`, `rpm -qf --qf '%{NAME}\n'` (the query ends in a newline, so the names of two owners of a file stay apart), `rpm --eval %{_rpmlock_path}`, `modprobe -R <modalias>`, `lsinitrd ...`, `systemctl is-enabled|is-active|show -p ...`, `restorecon -n -v <path>`, `virtqemud --version`, `<hook> --self-test`.
Changing calls: `grubby --update-kernel=ALL ...`, `grubby --update-kernel=<rescue kernel path> ...`, `dracut --force <image> <kver>`, `systemctl try-reload-or-restart <unit>`, `restorecon <path>`.

**Signals and cancellation (SEC-03).** `env.signal_guard()` is active around the locked part of `apply`, `rollback` and `hugepages alloc|free`, including any restore:
- SIGINT, SIGTERM, SIGHUP and SIGQUIT set `env.cancel` (the signal is logged); SIGTSTP, SIGTTIN and SIGTTOU are ignored. The previous handlers come back when the guard exits.
- `env.check_cancel()` raises `Cancelled` only at safe points: before each step, between kernels inside `InitramfsStep`, and before the final verification of apply (so a signal that arrives during the last command still cancels). A running grubby or dracut is never interrupted; children run in their own session (`start_new_session=True`), so terminal signals do not reach them.
- A cancelled apply restores like a failed one and exits 6 with "Cancelled by %(signal)s; the previous state was restored."
- Restore, rollback and undo never check `cancel`: they run to completion and then report "Interrupted; the restore finished first."
- Children inherit the setup-lock fd (`pass_fds`), so an orphaned grubby or dracut keeps the lock, and the next run that reaches the lock exits 11 instead of racing it. An apply does not get that far: its plan is refused with exit 8, because the orphan is a busy process and the record is open.
- Nothing is printed while a lock is held; results are printed after unlocking.

**Shutdown inhibitor.** Operations with a `KernelArgsStep` or `InitramfsStep` hold `env.inhibit("shutdown:sleep", ...)` from the lock to the end of apply or rollback: a logind `Inhibit(..., "block")` call through `Gio` with a 10 s D-Bus timeout, best effort (a failure or timeout is logged; SEC-18). The fd is not passed to children. Moving the helper out of the caller's cgroup (`systemd-run --scope`) is not done in Phase 4 (section 18, O-21).

**Package managers and the rpm lock (SEC-15, S-NF-07).** For operations with a `KernelArgsStep` or `InitramfsStep`:
- Before step 0 of apply, and before the undo of a rollback, `hostinspect.package_managers().busy` must be empty, else exit 8 `package-manager`: "%(name)s (pid %(pid)d) is changing packages or boot files; wait until it finishes, then run the command again."
- `commands` (`dnf`, `dnf5`, `dnf-3`, `rpm`, `yum`) and `daemons` (`packagekitd`, `dnf5daemon-serv`) never refuse by themselves. Most of them change nothing: Fedora's timer runs `dnf5 makecache` several times a day, and the daemons may sit idle for hours. rpm holds its lock through all scriptlets of a transaction, `%posttrans` and the file triggers included, so for root the next point decides about them. When one of them runs, the run has the note "Updates started in GNOME Software or with dnf while this runs can fail; start them again afterwards."
- `env.rpm_lock()` is taken right after that scan and held until the end of apply, restore or rollback. It opens the path printed by `rpm --eval %{_rpmlock_path}` (absolute, under `/var/lib/rpm` or `/usr/lib/sysimage/rpm`, a root-owned regular file, else no lock and a logged warning) and takes `fcntl.lockf(LOCK_EX | LOCK_NB)`. Busy means exit 8 `package-manager`, with the advice "A package manager, PackageKit or dnf5daemon is installing updates; wait until it finishes, then run the command again." While bluevm-host holds the lock, no other transaction can start: rpm and dnf in a terminal wait for it, and everything without a terminal, such as the updates of GNOME Software, dnf5daemon and PackageKit, fails at once, installs nothing and has to be started again. It is a POSIX record lock, as rpm uses, so it belongs to the helper process and is not kept by an orphaned child; after a `kill -9` only the setup lock protects the running dracut (residual risk, section 18).
- `env.before_mutating_call(argv)` scans `busy` again before every grubby and dracut call. With `env.phase == "apply"` a new busy process fails the step (restore follows). With `env.phase == "undo"` (restore, rollback) it is logged and the call proceeds: failing an undo would leave the host half-changed, and `verify_undone` catches any interference. Initramfs builds are the exception: before the initramfs undo touches a kernel, it waits for a busy `dracut` or `kernel-install` and leaves the kernel to the manual steps when that bounded wait expires (section 6.2, R1-SEC-NF-03), so neither its own `dracut` nor its `.tmp` removal races a build that the rpm lock does not stop.

### 5.2 HostWriter (`hostwrite.py`, S3)

```python
WRITE_ALLOWLIST = (   # (pattern, operations); matched one path component at a time with fnmatchcase
    ("/etc/modprobe.d/bluevm-vfio.conf", {"write", "remove"}),
    ("/etc/dracut.conf.d/bluevm-vfio.conf", {"write", "remove"}),
    ("/etc/libvirt/hooks", {"mkdir", "rmdir"}),
    ("/etc/libvirt/hooks/qemu.d", {"mkdir", "rmdir"}),
    ("/etc/libvirt/hooks/qemu.d/bluevm", {"write", "remove"}),
    ("/etc/libvirt/hooks/qemu.d/.bluevm-*", {"remove"}),          # strays only
    ("/etc/libvirt/hooks/.bluevm-*", {"remove"}),                 # temp files only
    ("/etc/kernel/cmdline", {"remove"}),                          # a file grubby seeded, section 6.1
    ("/boot/initramfs-*.img", {"write", "remove"}),               # restore from backup only
    ("/boot/initramfs-*.img.tmp", {"remove"}),                    # dracut leftovers
    ("/var/lib/bluevm", {"mkdir"}),
    ("/var/lib/bluevm/**", {"write", "remove", "mkdir", "rmdir"}),   # rmdir: orphan txid dirs, 5.6
    ("/run/bluevm", {"mkdir"}), ("/run/bluevm/**", {"write", "remove", "mkdir"}),
)
STORE_ROOTS = ("/var/lib/bluevm", "/run/bluevm")

class FileState:   # exists, ftype ('file'|'dir'|'symlink'|'other'), sha256, size, mode, uid, gid, context
class HostWriteError(Exception):   # .hostpath, .reason ('not-allowed', 'unsafe-path', 'verify', ...), .errno

class HostWriter:
    def __init__(self, env, faults=None): ...
    def state(self, hostpath) -> FileState
    def read(self, hostpath, limit=16 << 20) -> bytes
    def atomic_write(self, hostpath, data, mode, label=True) -> FileState
    def atomic_copy_in(self, src_hostpath, hostpath, mode, label=True) -> FileState   # streamed
    def copy_out(self, hostpath, dest_hostpath) -> FileState                         # streamed, 0600
    def remove(self, hostpath, expect=None) -> None
    def make_dir(self, hostpath, mode) -> bool                                        # True when created
    def remove_dir_if_empty(self, hostpath) -> bool
```

Path matching splits both the pattern and the normalized host path into components and matches them pairwise with `fnmatch.fnmatchcase`, so `*` never crosses `/`; `**` is allowed only as the last pattern component and matches one or more components (SEC-30). Store paths (under `STORE_ROOTS`) are bookkeeping: allowed without an active step and never labelled. Every other path needs `env.active_step` (T-01).

`atomic_write`, step by step:
1. **Check.** Allowlist and operation, step rule, tripwire (`env.root` resolves to `/` while armed raises `HostAccessForbidden`).
2. **Open the parent safely.** From `os.open(root, O_RDONLY|O_DIRECTORY|O_CLOEXEC)`, open each component with `O_RDONLY|O_DIRECTORY|O_NOFOLLOW|O_CLOEXEC` and `dir_fd`. A symlink component fails (ELOOP/ENOTDIR) as `unsafe-path`. Each directory below the root must be owned by `trusted_uid` and must not be writable by group or others (both bits checked separately, T-19).
3. **Pick the staging directory from the target** (SEC-13): `/etc/libvirt/hooks` for any target in `/etc/libvirt/hooks/qemu.d`, otherwise the parent. It must be on the parent's filesystem (`st_dev` through the injectable `self._fstat`). This holds for apply, undo and restore alike.
4. **Create the temp file** `.bluevm-<basename>.<8 hex>.tmp` with `O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW|O_CLOEXEC`, mode 0600, `dir_fd` of the staging directory.
5. **Fill it.** Write, `fsync`, `fchown(trusted_uid, trusted_gid)`, `fchmod(mode)`. The final mode is set explicitly, so the result does not depend on the umask (T-09).
6. **Rename** with `os.replace(..., src_dir_fd, dst_dir_fd)`, then `fsync` both directories. The temp file already has its final mode, which is why qemu.d targets stage in `/etc/libvirt/hooks`: libvirt executes only files named after drivers there [F: 4.8], so no executable temp file ever appears in `qemu.d`.
7. **Label** (when `label` and SELinux is enabled): `labeler.restore(hostpath)`, then `labeler.check(hostpath)` must be true. Labels are defined as the policy default (SEC-26).
8. **Read back** through a fresh `O_NOFOLLOW` open: sha256, mode, uid and gid must match, else `HostWriteError("verify")`.
9. **On failure** after step 4: unlink the temp file if it still exists, then re-raise. (A crash can still leave one; undo removes `.bluevm-*` strays in the staging and target directories.)

`remove()` opens the parent the same way, `fstatat(AT_SYMLINK_NOFOLLOW)`, compares with `expect` when given, unlinks with `dir_fd`, and fsyncs the directory. `make_dir()` creates with `mkdir`, then `chown` and `chmod` to the exact owner and mode (T-09), and runs `restorecon` on non-store paths.

`faults` names test fault points: `open-parent`, `create-temp`, `write`, `fsync`, `chown`, `chmod`, `rename`, `fsync-dir`, `label`, `verify`, `st-dev`. Each fires immediately before its action and carries the target host path, so a `FaultPlan` can pick one occurrence by path and count. A fault either raises an exception or freezes the tree and crashes (section 12.2).

`SELinuxLabeler(env, getxattr=os.getxattr)`:
- Disabled when `/sys/fs/selinux/enforce` does not exist under the root.
- `restore(hostpath)`: Runner `[restorecon, hostpath]`, mutating. `check(hostpath)`: Runner `[restorecon, "-n", "-v", hostpath]`, true when it prints nothing and the command exits 0 (a failing `restorecon` raises `CommandError` through `check=True`, so empty output after a failure never counts as "labelled"). `context(hostpath)`: the `security.selinux` xattr (informational only).
- Never `chcon`, `setenforce`, `setsebool` or `semanage`.

### 5.3 Plan, Change and Refusal (`txn.py`)

```python
class Change:     # __slots__ change_id, kind, action, target, params, summary, diff, details
    # change_id: stable, e.g. "file:/etc/modprobe.d/bluevm-vfio.conf", "kernel-args", "initramfs:<kver>"
    # kind: "file" | "dir" | "strays" | "kernel-args" | "initramfs" | "service" | "hugepages" | "record"
    # action: "create" | "update" | "remove" | "ensure" | "reload" | "reserve" | "release" | "abandon"
    # params: JSON-native, untranslated, no floats; summary: translated; details: root-only lines
class Refusal:    # __slots__ code, message, advice
class Plan:       # __slots__ operation, changes, steps, notes, warnings, refusals,
                  #           reboot_required, complete_view, backup_bytes, satisfied
    def digest(self):
        payload = {"format": 1, "operation": self.operation,
                   "changes": [[c.change_id, c.kind, c.action, c.target, c.params]
                               for c in self.changes]}
        data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return "sha256:" + hashlib.sha256(data.encode("ascii")).hexdigest()
```

The digest is based on intent. `changes` and their `params` hold only values an unprivileged inspection can compute (content hashes, token lists, kernel versions, page counts); where the current state is root-only (the files under `/etc/libvirt`, the initramfs contents), the change is an `ensure` of the wanted state. Root-only facts go into `details` and may only **add refusals**; they never add, drop or alter an entry of `changes` (SEC-10 item 4, T-02). Steps have "ensure" semantics, so applying them does not depend on root-only facts. A root run may also find that every change is already in effect (the hook is current, no image needs a rebuild): the planner then sets `plan.satisfied`, which is not part of the digest, and `run_operation` ends with "Nothing to do." and exit 0 before any digest comparison (section 3.4 step 5). A test runs every transactional operation (setup-iommu, setup-vfio, remove-vfio, install-hooks, remove-hooks) unprivileged with the denying HostFS and as root, on the fresh and on the configured reference host, and requires equal digests (section 12.3). When privileged and unprivileged views still differ, the GUI gets exit 10 with the new plan and asks again; a test covers that path (T-16).

### 5.4 Step kinds

```python
class Step:
    kind = None
    derived = False                  # re-run after all non-derived undos (initramfs, service reload)
    restart_required = False         # its change and its undo act only after a restart (R6-T-02)
    def __init__(self, ...):
        self.before = None           # filled by snapshot(); set here so pylint W0201 stays quiet (T-24)
        self.after = None
        self.status = "pending"
    def change(self) -> Change
    def snapshot(self, env, txdir)   # fills self.before and backups (write-ahead)
    def apply(self, env, txdir)      # fills self.after
    def verify_applied(self, env) -> list   # problem strings, empty when good
    def drift(self, env) -> list            # changes by others since apply
    def preview_undo(self, env) -> list     # Change lines for the rollback preview
    def undo_notes(self, env) -> list       # translated notes for the rollback preview; base: [] (R5-tests-F-03)
    def undo(self, env, txdir)              # idempotent, handles partial apply
    def after_undo_all(self, env, txdir)    # derived steps only
    def verify_undone(self, env) -> list
    def to_json(self) -> dict
    @classmethod
    def from_json(cls, data) -> "Step"

STEP_KINDS = {                       # kind -> "module:Class", resolved lazily (T-07)
    "file": "virtinst.bluevm.txn:FileStep",
    "dir": "virtinst.bluevm.txn:DirStep",
    # coordinator lines: "kernel-args" (S4), "initramfs" (S5), "service-reload" (S7)
}
```

`Step.from_json()` resolves `STEP_KINDS[kind]` with `importlib.import_module`; an unknown kind is refused with "created by a newer bluevm-host". A fresh process that imports only `virtinst.bluevm.txn` can therefore load every record.

`restart_required` is a class attribute: `KernelArgsStep` (S4) and `InitramfsStep` (S5) set it to True, because kernel arguments and initramfs images act only at the next boot; `FileStep`, `DirStep` and `ServiceReloadStep` keep False. A rollback derives the record's `reboot_required` from it (section 5.5 rollback step 8), so S3, S4 and S5 share one rule for a restart after a rollback (R6-T-02).

| Step | Snapshot | Apply | Verify | Undo |
|---|---|---|---|---|
| `FileStep(path, content, mode, marker)` | `FileState`; `copy_out` to `backup/<i>-<n>.bin` when the file exists | `atomic_write` | sha256, mode, owner, `labeler.check` | Did not exist before: `remove(expect=after)`. Existed: `atomic_copy_in(backup)` with the earlier mode and owner; the label becomes the policy default. Current state already equals the earlier one: nothing. Removes `.bluevm-*` strays in the staging and target directories. |
| `FileStep(path, remove=True)` | same | `remove(expect=before)` | path absent | `atomic_copy_in(backup)` |
| `DirStep(path, mode)` | exists? (`before.exists`) | `make_dir` + `restorecon`, records `created` | directory, mode, owner, `labeler.check` | If `before.exists` was false, for every status other than `pending`: `remove_dir_if_empty` (a missing directory is already undone), unless the record holds `created: false` (the directory appeared between the snapshot and `make_dir`). `created` reaches disk only with the `applied` save, so after a crash between `make_dir` and that save `before` decides (T-NF-05). A non-empty directory is left and reported. |
| `KernelArgsStep` (6.1) | args per entry, default index, rescue entry, `/etc/kernel/cmdline` and `GRUB_CMDLINE_LINUX` tokens, and the `seed` of a missing `/etc/kernel/cmdline` | one ALL call, one rescue call | multisets per entry, default index, both files | inverse ALL call unless every part is already at its before stage (the rescue entry keeps its arguments), then the removal of a seeded `/etc/kernel/cmdline` |
| `InitramfsStep` (6.2), derived | `FileState` and backup of each kernel's image | leftover `.tmp` sweep, then `dracut --force` per kernel | `lsinitrd` content | per kernel, `added-after` kernels included: see 6.2 |
| `ServiceReloadStep(units)` (6.3), derived | active units | `systemctl try-reload-or-restart` per active unit | still active | `after_undo_all` reloads again |

### 5.5 Engine: `txn.apply`, `txn.rollback`, `txn.abandon`

```python
def apply(env, store, operation, argv, plan, replan) -> TxResult
def rollback(env, store, txid, dry_run=False, expect=None, confirm=None) -> TxResult
def abandon(env, store, txid, dry_run=False, expect=None, confirm=None) -> TxResult
class TxResult:   # __slots__ state, txid, exit_code, messages, manual_steps, reboot_required
```

**Open records** are in state `applying`, `restoring`, `rolling-back`, `restore-failed` or `rollback-failed`. A record's change ids are the `change_id`s of the plan it applied, which the record stores as `change_ids` (section 5.6). While an open record O exists, a changing command is refused with exit 8 `open-transaction` (naming O's txid, and advising `rollback TXID` or, after a manual repair, `rollback TXID --abandon`), with these exceptions (SEC-08, S-R2-01):
- `rollback TXID --abandon` of any record that is open, `applied` or invalid, O included: no other record, open or invalid, ever refuses it, because it changes only blueVM's bookkeeping, under the setup lock (below);
- `rollback TXID` of O itself, and of another open record none of whose change ids is a change id of O;
- `remove-hooks` and `remove-vfio`, when none of their change ids is a change id of O (for example `remove-vfio` while a `setup-iommu` record is open).

A txid directory whose `record.json` fails the validation of section 5.6 (unparseable included), or that has no `record.json` but holds more than `.bluevm-*.tmp` files, is **invalid**. Its change ids are unknown, but the operation part of its txid names the operation that wrote it (`--abandon` and `reconcile()` rely on that too), and each operation's change ids fall in a fixed class, `txn.OPERATION_CHANGE_IDS` (`fnmatch` patterns, S3): `setup-iommu` → `kernel-args`; `setup-vfio` and `remove-vfio` → `file:/etc/modprobe.d/bluevm-vfio.conf`, `file:/etc/dracut.conf.d/bluevm-vfio.conf`, `initramfs:*`; `install-hooks` and `remove-hooks` → `dir:/etc/libvirt/hooks`, `dir:/etc/libvirt/hooks/qemu.d`, `strays:/etc/libvirt/hooks/qemu.d`, `file:/etc/libvirt/hooks/qemu.d/bluevm`, `service-reload`. An invalid txid therefore blocks like an open record whose change ids are that whole class (R1-SEC-NF-02): every changing command exits 8 `record-invalid` (naming the txid and advising `sudo bluevm-host rollback TXID --abandon`), with the exceptions above read against the class: it refuses no `rollback TXID --abandon`, its own and every other included (S-R2-01); `rollback TXID` of an open record runs when none of that record's change ids matches a pattern of the class; `remove-hooks` and `remove-vfio` run when none of their planned change ids matches one. An invalid `setup-vfio` record (a newer format after a package downgrade, or a damaged file) thus blocks `remove-vfio` but not `remove-hooks`, and an invalid `setup-iommu` record blocks neither. A txid whose operation part is not in `OPERATION_CHANGE_IDS` has the class `*`: it blocks every changing command, the two remove commands and the rollback of every open record included, but no `--abandon` (SEC-08). The rule is evaluated after `store.reconcile()` (section 5.6), so a directory left by a crash before its first record write is never mistaken for an open or invalid record.

**Several blocking records** (S-R2-01). Because no record refuses an `--abandon`, open and invalid records never lock each other: they are resolved one at a time, in any order. After a package downgrade every record that the newer version wrote is invalid (section 5.6), and each is abandoned in turn; an open record that an emergency exit left beside an invalid record of a non-overlapping operation is rolled back, and the invalid one abandoned, in either order; two open records without a shared change id roll back in either order. Two open records that share a change id cannot arise from these rules, because an open record refuses every command that overlaps it; should a damaged store hold them anyway, the rollback of each is refused because of the other, and either can be abandoned after a manual repair.

**Apply** (after the confirmation of section 3.4; nothing below prompts):
1. `store.ensure_layout()` (bookkeeping; idempotent: it creates each missing store directory with its mode and repeats its one-time `restorecon` of the `STORE_LABEL_DIRS` directories until `journal.json` exists, so the next changing command completes a layout that a crash interrupted; T-NF-05). Enter `env.signal_guard()`, the inhibitor when needed, and `store.lock(timeout=30)` on `/run/bluevm/setup.lock`; a timeout exits 11. Then `store.reconcile()` (section 5.6).
2. The open-record rule above.
3. `fresh = replan()`; a different digest exits 10 and prints the fresh plan.
4. For kernel-argument or initramfs operations: the package-manager scan and `env.rpm_lock()` (exit 8 when busy).
5. `txid = store.new_txid(operation)`; `store.open_record(record)` with `state="applying"` and every step `pending`, before any host change: the journal entry first, then `record.json` (section 5.6). `env.phase = "apply"`.
6. For each step `i`: `env.check_cancel()`; `env.active_step = step`; `snapshot()` then status `snapshotted`; status `applying`, `apply()`; `verify_applied()` (problems raise `StepFailed`); status `applied`; `env.active_step = None`. Every status change is saved with `store.save(record)` (record only).
7. `env.check_cancel()`; verify every step once more; `store.transition(record, "applied", applied_at=..., reboot_required=plan.reboot_required)`; apply the retention rule (5.6). Locks are released, then the result is printed (exit 0).

**Failure or cancel during apply** (any `Exception`, `StepFailed` or `Cancelled` at step `i`; during step 7, `i` is the last step):
1. Mark step `i` `failed`; `store.transition(record, "restoring", failure=...)`; `env.phase = "undo"`.
2. Undo steps `i ... 0` in reverse (`undoing`, then `undone` or `undo-failed`), each with `env.active_step` set to that step; step `i` too, because undo handles partial work.
3. `after_undo_all()` for derived steps, then `verify_undone()` for every step, each with `env.active_step` set to the step it runs for (T-NF-09: `after_undo_all` makes mutating calls, which the step rule of section 2 would otherwise refuse with `HostChangeOutsideStep`).
4. Clean: `store.transition(record, "failed-restored")`, exit 6 with the cause. Otherwise `store.transition(record, "restore-failed")`, exit 7, and `manual_steps` holds exact commands (for example `cp /var/lib/bluevm/transactions/<txid>/initramfs/<kver>.img /boot/initramfs-<kver>.img`); the record stays open.

No state-writing code runs in a `finally` block of the engine or a step: a crash must leave exactly what a SIGKILL leaves, and the frozen-copy crash tests (section 12.2) check that.

**Crash** (SIGKILL, power loss, OOM kill). The outcome depends on the window (T-05, T-NF-05):
- **Before `record.json` is first renamed in** (at most the txid directory, a `.bluevm-*.tmp` file in it and the journal entry `applying` exist; a crash in `store.ensure_layout()`, `reconcile()` or `new_txid()` before the txid directory is made leaves none of them): the host is unchanged, because no step runs before the record exists. The next changing command's `store.reconcile()` removes an orphan directory and closes its journal entry as `interrupted`, adding the entry when the crash came before the journal write; the next apply then succeeds. `rollback TXID` of such a txid prints "Nothing to do", exit 0.
- **After the record exists**: the record stays `applying` or `restoring` with per-step statuses, and the journal shows the same state or the one before it (section 5.6). `check` exits 5 with the `setup-transactions` ERROR; later changing commands follow the open-record rule (exit 8). Rollback undoes every step whose status is not `pending` (`undone` and `undo-failed` steps again, so an interrupted restore or rollback is finished); undo is idempotent and compares the current state with `before` and `after`, and a part that already equals `before` is neither drift nor changed again (rollback step 4), so the rolled-back host equals the start tree.
- **During a rollback**: on disk the record stays `applied` until the `rolling-back` write lands, and `rolling-back` until the `rolled-back` write lands. Running the same rollback again resumes it (exit 0), or prints "Nothing to do" (exit 0) once `rolled-back` is on disk. A crash after that write can leave the journal one state behind and the record's initramfs backups in place; the next `reconcile()` corrects both (section 5.6, rule 1).

**`rollback TXID` / `rollback --last`** (same order as apply: preview, confirm, lock, re-plan; SEC-19):
1. Load and validate the record without the lock (records are 0600, so this needs root; unprivileged `--dry-run` reports "needs root"). `--last` picks the newest record that is open or `applied`. When the txid directory exists, it decides: an invalid directory exits 8 `record-invalid` (only `--abandon` accepts it); a directory without `record.json` that holds at most `.bluevm-*.tmp` files gives "Nothing to do: %(txid)s stopped before it changed anything", exit 0; without `--dry-run` it first takes the lock and runs `store.reconcile()`, which changes only blueVM's own bookkeeping. Without a directory the journal decides: an `interrupted` entry, which is what `reconcile()` rule 2 leaves after it removed the directory, gives the same "Nothing to do", exit 0, because the journal state takes precedence over the missing directory (R1-tests-NF-D); a `lost` entry, any other entry or no entry: exit 8 `record-missing`, advice "see 'Removing blueVM by hand' in docs/BLUEVM-HOST.md" (section 11.6).
2. State `rolled-back`, `failed-restored` or `abandoned`: "Nothing to do", exit 0. When the journal entry of that txid shows another state, because a crash came between the two writes of `transition()` (section 5.6), a run without `--dry-run` first takes the lock and runs `store.reconcile()`, which changes only blueVM's bookkeeping, as step 1 does for a directory that holds only temp files, so unprivileged views stop showing the record as unfinished (R6-H-06).
3. A later record that is `applied` or open and shares a change id: exit 8 `later-transaction`, listing those txids. Then the blocking rules above, against every other open or invalid record: exit 8 `open-transaction` or `record-invalid` for one that overlaps this record (an open record that shares a change id with it, an invalid record whose class matches one of its change ids), and for any of them when this record is `applied` (S-R2-01).
4. Build the inverse plan from `step.preview_undo()` and `step.drift()`, and its `notes` from `step.undo_notes()` of every step, in step order and without duplicates; notes are not part of the digest (section 5.3; R5-tests-F-03). Removed kernels and boot entries are "gone": listed, never restored, rebuilt or counted as drift (SEC-09). Drift is a refusal `drift` with the advice "check the file, then run 'bluevm-host rollback TXID --abandon' or the matching remove command" (`--discard-later-changes` is gone, T-16). A part (a file, a directory, a kernel image, a boot entry or `/etc/kernel/cmdline`) whose current state equals its recorded `before` is already undone, for example after a crash during an earlier restore or rollback: `drift()` never reports it, `preview_undo()` lists it as "Already undone", and `undo()` leaves it as it is. Each preview line is a `Change`; a line for a part that the undo leaves as it is has the action `ensure` and the params `{"undo": "done"}` ("Already undone"), `{"undo": "keep"}` ("Keep", section 6.1) or `{"undo": "gone"}` (a removed kernel or boot entry, "Skip ...", R5-tests-F-07), so the JSON preview and the plan digest record the decision, not only the translated summary (R4-S-10). A `KernelArgsStep` compares each part with its before stage and its after stage as section 6.1 defines them, both computed from the record, so they exist even when a crash came before the `applied` save; the before stage of a `/etc/kernel/cmdline` that grubby created during the change also includes the file holding the recorded `seed`, which only the removal of undo step 2 finishes. Such a file is therefore exempt from the "Already undone" line while it exists: `preview_undo()` lists it as Remove or Keep (section 6.1; R3-tests-NF-B), and its removal runs even when every part is already at its before stage and no grubby call is made (T-NF-05). Only a state that equals neither stage can be drift, so a rollback interrupted at any point can be run again (T-NF-05).
5. Render; refusals exit 8; `--dry-run` exits 0; not root exits 9; `--expect-plan` mismatch exits 10; confirmation as in section 3.4.
6. Signal guard, inhibitor, `store.lock(30)`, `store.reconcile()`, `rpm_lock` when needed; reload the record, evaluate steps 2 and 3 again on the reloaded store (another run may have left a blocking record since the preview), rebuild the plan; a different digest exits 10.
7. `store.transition(record, "rolling-back")`; `env.phase = "undo"`; undo every step whose status is not `pending`, in reverse, then `after_undo_all` and `verify_undone`, each with `env.active_step` set to the step it runs for (T-NF-09).
8. Success: `store.transition(record, "rolled-back", rolled_back_at=..., reboot_required=...)`, delete this record's initramfs backups, exit 0. `reboot_required` is true when a step that step 7 undid has `restart_required` (section 5.4; R6-T-02), and `rolled_back_at` is what makes such a record restart-pending (section 5.6; R5-S-01). Failure: `store.transition(record, "rollback-failed")`, exit 7 with manual steps; running rollback again resumes.

**`rollback TXID --abandon`** (root, confirmed; SEC-08): for a record that is open, `applied` or invalid. No other record, open or invalid, refuses it (S-R2-01). The preview shows, per step, the current state next to the recorded `before` and `after` (hashes, modes, kernel statuses) and the manual steps that would finish the job, including the removal of a leftover initramfs temp file (section 6.2). After confirmation and under the lock (`store.reconcile()` first), only blueVM's bookkeeping changes: `store.transition(record, "abandoned", abandoned_at=...)` writes the record and then the journal entry, so `check` and `history` stop listing it as unfinished (S-NF-03). The host is not touched; backups are kept (they may be needed for the manual steps); the record no longer blocks anything.

An **invalid** record (SEC-08): the preview shows the validation error, the file's size and sha256, and the generic manual steps of section 11.6 for the operation named in the txid. After confirmation, `record.json` is copied to `record.json.invalid` with `HostWriter.copy_out` (0600; an existing `record.json.invalid` is never overwritten), then a minimal record replaces `record.json` with `atomic_write`: `{"format": 1, "txid", "operation": <the operation part of the txid>, "state": "abandoned", "created": <from the txid>, "updated", "abandoned_at", "change_ids": [], "steps": [], "invalid_record": "record.json.invalid"}`; then the journal entry is updated. Without a `record.json` (a directory with more than temp files) only the minimal record is written. A crash at any point leaves the directory invalid or abandoned, so `--abandon` can be repeated.

### 5.6 State store (`TxStore`, S3)

`TxStore(env)` derives every path from `env.root`, writes through `HostWriter` (bookkeeping) and opens locks with `O_RDWR|O_CREAT|O_NOFOLLOW|O_CLOEXEC`, mode 0600, owner checked with `fstat`. `lock(timeout)` loops `fcntl.flock(LOCK_EX|LOCK_NB)` with `env.sleep(0.1)` until `env.monotonic()` passes the deadline, so tests never wait (T-13); the fd is put in `env.inherit_fds` while held.

**Record and journal writes (S-NF-03, T-NF-03, SEC-08).** The journal is kept in step with the records by four `TxStore` methods; nothing else writes either file, and all four run under the setup lock:
- `open_record(record)` writes the journal entry (state `applying`) first and then `record.json`, so a crash can never leave a record that the journal does not list.
- `save(record)` writes `record.json` only (step statuses, `updated`); it never changes `state`.
- `transition(record, state, **fields)` sets `state`, `updated` and the given fields, writes `record.json` and then the journal summary. Every state change after `applying` goes through it, `abandoned` included. A crash between the two writes leaves the journal one state behind, which `reconcile()` corrects.
- `reconcile()` runs at the start of every changing command, right after the setup lock is taken (section 5.5), and writes the journal only when something changed:
  1. A txid directory with a valid record: the journal entry is set from the record (added when missing). For a record in `rolled-back` or `failed-restored`, initramfs backups that a crash right after that transition left behind are deleted, as the retention rule below requires (T-NF-05).
  2. A txid directory without `record.json` that holds nothing or only `.bluevm-*.tmp` files: those files and the directory are removed (bookkeeping `remove` and `rmdir`), and the journal entry becomes `interrupted` (added, with operation and `created` from the txid, when missing).
  3. A txid directory whose record is invalid, or that has no `record.json` but other content: journal entry `invalid`.
  4. A journal entry whose txid directory is gone and that is not `interrupted`: `lost`.
  5. A name under `transactions/` that is not a valid txid: logged and ignored.
  6. An unreadable or invalid `journal.json`: copied to `journal.json.invalid` with `copy_out` (replacing an older copy) and rebuilt by rules 1–4.

Readers: `store.records()` (root) loads and validates every txid directory and classifies it as rules 1–3 do, without writing. `store.entries()` (root) returns `records()` plus every journal entry whose txid has no directory, classified as rule 4 does (`interrupted` stays `interrupted`, any other state is shown as `lost`); when a txid has both, the directory's classification wins (R1-tests-NF-D). `store.journal()` (unprivileged) reads `journal.json`. `check` #1 (section 4.2), `history` (section 6.5) and `rollback --last` use `entries()` as root and `journal()` otherwise, so once `reconcile()` has run both list the same `interrupted` and `lost` txids; an unreadable journal adds nothing to `entries()` (logged), and read without root it gives "Needs root to check". Journal states are the record states plus `interrupted` and `lost` (both closed) and `invalid` (blocking, section 5.5).

```
/var/lib/bluevm/                        0755 root:root  (first changing command; restorecon once)
  journal.json                          0644  {"format": 1, "transactions": [summary, ...]}
  transactions/                         0700
    <txid>/                             0700  created with an exclusive mkdir (retry on EEXIST, T-14)
      record.json                       0600  record format 1
      backup/<step>-<n>.bin             0600  previous bytes of changed files
      initramfs/<kver>.img              0600  previous initramfs images
      logs/<phase>.log                  0600  argv, exit codes, stdout/stderr of each command
/run/bluevm/                            0755  tmpfiles.d entry; created by bluevm-host or the hook if missing
  setup.lock                            0600  bluevm-host transactions (held fd inherited by children)
  hugepages.lock                        0600  hook and hugepage commands
  hugepages/                            0700  ledgers (section 7.5), 0600 each
```

A txid is `clock().strftime("%Y%m%dT%H%M%SZ") + "-" + operation + "-" + rand_hex(2)`.

Record format 1 (example):
```json
{
  "format": 1, "txid": "20261221T101500Z-setup-vfio-0001", "operation": "setup-vfio",
  "argv": ["setup-vfio", "--gpu", "0000:01:00.0", "--yes"], "tool_version": "5.1.0",
  "requested_by_uid": 1000, "from_source": false, "code_dir": "/usr/share/virt-manager",
  "created": "2026-12-21T10:15:00Z", "updated": "...", "state": "applied", "applied_at": "...",
  "plan_digest": "sha256:...", "reboot_required": true, "fallback": "rescue",
  "change_ids": ["file:/etc/dracut.conf.d/bluevm-vfio.conf", "file:/etc/modprobe.d/bluevm-vfio.conf",
                 "initramfs:7.2.11-300.fc45.x86_64"],
  "steps": [
    {"index": 0, "kind": "file", "path": "/etc/modprobe.d/bluevm-vfio.conf", "status": "applied",
     "content_sha256": "...", "mode": 420, "marker": "# Managed by bluevm-host",
     "before": {"exists": false}, "backup": null,
     "after": {"exists": true, "ftype": "file", "sha256": "...", "size": 211, "mode": 420,
               "uid": 0, "gid": 0, "context": "system_u:object_r:modules_conf_t:s0"}},
    {"index": 2, "kind": "initramfs", "derived": true, "status": "applied",
     "kernels": [{"kver": "7.2.11-300.fc45.x86_64",
                  "image": "/boot/initramfs-7.2.11-300.fc45.x86_64.img", "status": "applied",
                  "before": {"exists": true, "sha256": "...", "size": 70123520, "mode": 384},
                  "backup": "initramfs/7.2.11-300.fc45.x86_64.img", "after": {"sha256": "..."}}]}
  ],
  "failure": null, "rollback": null, "rolled_back_at": null, "abandoned_at": null
}
```

**Validation on load (SEC-31).** `format` ≤ 1 (higher: "created by a newer bluevm-host"); txid regex; operation in the known set; every step kind in `STEP_KINDS`; every path matches `WRITE_ALLOWLIST` with the needed operation; backup names match `^backup/[0-9]+-[0-9]+\.bin$` or `^initramfs/<kver>\.img$`; kver matches `^[0-9A-Za-z._+~^-]{1,128}$` and does not start with `-`; modaliases match `^pci:[0-9A-Za-z*]+$`; hashes are 64 hex digits; integers are ints; `fallback` is null, `"rescue"` or a valid kver; `change_ids` (the applied plan's change ids, stored by `open_record`) is a sorted list of distinct strings, each matching a pattern of `OPERATION_CHANGE_IDS` for the record's operation (section 5.5; S-R2-01); the kernel-argument step's `recovery` holds strings only (section 6.1) and is displayed, never run. An abandoned record with an empty step list, `invalid_record` equal to `"record.json.invalid"` and an operation equal to its txid's operation part is valid (section 5.5). An invalid record is refused with `record-invalid` (exit 8); only `--abandon` accepts it.

The journal summary holds `txid`, `operation`, `state`, `created`, `updated`, `applied_at`, `rolled_back_at`, `abandoned_at`, `reboot_required` and, for setup-vfio, `fallback`: no paths and no contents, so the GUI reads it without root.

**Restart pending** (R5-S-01, R6-T-01). The last change of a record is the time it last changed the host as far as blueVM knows: the `applied_at` of an `applied` record, the `rolled_back_at` of a `rolled-back` one, and the `abandoned_at` of an `abandoned` one, because any manual repair came before the `--abandon`; other states have none. A record is restart-pending when it is `applied` or `rolled-back`, has `reboot_required`, and its last change came after the current boot (`btime` in `/proc/stat`). `failed-restored` never is, because its restore put the host back. `abandoned` is not either: after a manual repair or a drift refusal blueVM does not know what the change left on the host, so the checks that read the host itself cover it, check #4 by comparing the configured kernel arguments with `/proc/cmdline` and check #5 with its "No record shows when the configuration was written" line (R6-H-05, R6-T-09). An open or invalid record is check #1's ERROR. One S3 module implements the rule for every caller: `txn.last_change(entry)`, `txn.restart_pending(entries, btime)`, which returns the restart-pending entries ordered by last change, latest first, ties broken by the later txid, and `txn.latest_change(entries, operations)`, which returns the entry of those operations with the latest last change, or None. Each takes records or journal summaries alike, which hold the same fields: root passes `store.entries()`, an unprivileged run `store.journal()`. Check #1, the REBOOT column of `history` (section 6.5) and check #5 (section 4.2) call them, and check #5 asks `latest_change()` which way the setup-vfio or remove-vfio record that changed the host last changed the configuration, leaving out `rolled-back` setup-vfio records (section 4.2). "Latest" is never the newest txid: overlapping records are rolled back in reverse creation order, so after setup-vfio, a restart, remove-vfio, a restart, setup-vfio and `rollback --last` twice, the record that changed the host last is the rolled-back remove-vfio, although the second setup-vfio has the newer txid (R6-H-01).

**States.** `applying` → `applied`; failed apply → `restoring` → `failed-restored` or `restore-failed`; rollback → `rolling-back` → `rolled-back` or `rollback-failed`; any open, applied or invalid record → `abandoned`. Step statuses: `pending`, `snapshotted`, `applying`, `applied`, `failed`, `undoing`, `undone`, `undo-failed`; per kernel or entry also `gone`; per kernel also `added-after` (section 6.2). Journal-only states: `interrupted`, `lost` and `invalid` (above).

**Versioning.** `RECORD_FORMAT = JOURNAL_FORMAT = LEDGER_FORMAT = HOOK_FORMAT = 1`. Readers refuse higher formats. Lower formats would go through explicit `_migrate_*` functions; none exist yet.

**Retention (SEC-16).**
- Records are kept. Initramfs backups are deleted when their record reaches `rolled-back` or `failed-restored`; `reconcile()` rule 1 deletes any that a crash right after that transition left behind.
- Image backups are kept only for the newest `applied` setup-vfio or remove-vfio record per kernel; after a successful apply, older applied records lose their image backups (logged; the record is marked `pruned` with `store.save` before the files are deleted, so a crash never leaves a record that points to a deleted backup). Rolling back such a record regenerates instead of restoring; its preview says "Rebuild (backup pruned)".
- Backups of `abandoned` records are kept; `history TXID` shows their size and path, and docs/BLUEVM-HOST.md explains how to delete them.
- Backups contain what the images contain: kernel modules, firmware and configuration copied into the initramfs (on some systems `/etc/crypttab` or key files). They are 0600 under 0700 directories, and they also end up in snapshots of `/var`.

---
## 6. Operations

Every changing command also gets the general refusals `container` (SEC-34, from `hostinspect.container_state`) and `open-transaction` (section 5.5).

### 6.1 `setup-iommu` (`bootargs.py`, S4)

**Inspect.** `IOMMUSnapshot(vendor, firmware_table_present, group_count, domain_types, booted, etc_kernel_cmdline, grub_cmdline_linux, entries, default_index, rescue, backend)`. `booted` is `/proc/cmdline`; `etc_kernel_cmdline` and `grub_cmdline_linux` are token lists or None (both files are 0644); `entries` and `default_index` are root-only (None without root).

**Token sets.** `ADDABLE = {"intel_iommu=on", "intel_iommu=on,igfx_off", "iommu=pt"}`, `REMOVABLE = {"amd_iommu=off", "intel_iommu=off", "iommu=off"}`. `amd_iommu=on` is never added and no longer removed (`--clean-invalid` is gone, T-16); a unit test asserts the planner never emits a token outside these sets for any input.

**Places.** The *places* are `/proc/cmdline` (this boot), `/etc/kernel/cmdline` when it exists and `GRUB_CMDLINE_LINUX` when it has at least one argument; the last two are the *files*. grubby rewrites `GRUB_CMDLINE_LINUX` only when its value is not empty: without `/etc/default/grub`, without the line and with an empty value everything stays as it is (tried with grubby 8.40-91 of Fedora 45), so no change gets there and no undo has anything to give back there. grub2-mkconfig writes the arguments of every boot entry anew from `GRUB_CMDLINE_LINUX` and `GRUB_CMDLINE_LINUX_DEFAULT` (`hostinspect.mkconfig_cmdline()`), so the plan and check #4 then say that a later grub2-mkconfig writes the boot entries without an added argument, unless the second variable has it. For the same reason a plan must not take the last argument out of `GRUB_CMDLINE_LINUX`, because the inverse call could not put it back there. The *setting* of a key in a place is all of its values there, so a key that occurs twice has a setting of two values. Arguments *turn VT-d on* when they hold one `intel_iommu=`, whose value has the word `on`, and no `iommu=off`. A *touched* key is a key of the plan's add, remove and replaced tokens.

**Pure planner** `plan_setup_iommu(snapshot, iommu_pt=False) -> Plan`. The token decision uses only world-readable inputs (`booted`, `etc_kernel_cmdline`, `grub_cmdline_linux`); root-only facts only add refusals (SEC-10). The first row that fits decides. A plan changes only what its undo, the inverse grubby call, gives back to every place, so a token that is removed or replaced must be the whole setting of its key in every place. Check #4 (section 4.2) follows the same rows: it offers `setup-iommu` exactly when an unprivileged plan has changes and no refusal, apart from the general refusals `container` and `open-transaction`, which checks #1 and #2 report, and as root also not for a `backend` or `kernelopts` refusal that only root sees (S2 review, V-01).

| Vendor | Firmware table | Groups | Arguments | Plan |
|---|---|---|---|---|
| amd | IVRS missing | 0 | any | Refusal `firmware-iommu-off` ("Enable IOMMU in the firmware setup; 'Auto' may not be enough") |
| amd | IVRS present | > 0 | any | Nothing to do: "IOMMU is active; AMD needs no kernel parameter" |
| amd | IVRS present | 0 | no place has `amd_iommu=off` or `iommu=off` | Refusal `iommu-inactive` (advice: read `journalctl -k -b` as root for AMD-Vi messages) |
| amd | IVRS present | 0 | at least one of the two files counts as a place, and `/proc/cmdline` has one of them, no file does | Nothing to do; note "restart pending" |
| amd | IVRS present | 0 | each one that a place has is in every place the whole setting of its key | Remove the ones present |
| amd | IVRS present | 0 | otherwise | Refusal `duplicate-args`, or `entries-differ` when no key occurs twice |
| intel | DMAR missing | 0 | any | Refusal `firmware-iommu-off` (VT-d) |
| intel | DMAR present | > 0 | any | Nothing to do |
| intel | DMAR present | 0 | `/proc/cmdline` turns VT-d on | Refusal `iommu-inactive` (DMAR messages) |
| intel | DMAR present | 0 | at least one of the two files counts as a place, and every file turns VT-d on, and has `igfx_off` when any place has it | Nothing to do; note "restart pending" |
| intel | DMAR present | 0 | no place has `intel_iommu=` | Add `intel_iommu=on` |
| intel | DMAR present | 0 | `intel_iommu=igfx_off` is the whole setting in every place | Add `intel_iommu=on,igfx_off` (replaces it; `igfx_off` is never dropped) |
| intel | DMAR present | 0 | `intel_iommu=off` is the whole setting in every place | Add `intel_iommu=on` (replaces it; recorded as replaced) |
| intel | DMAR present | 0 | otherwise: another value, or not the same setting in every place | Refusal `duplicate-args` when `intel_iommu` occurs twice in a place, else `existing-value` |
| intel | (any of the "add" rows) | | some place has `iommu=off` | Also remove `iommu=off` when it is the whole `iommu` setting of every place; otherwise the refusal of the AMD rows |
| other | any | any | any | Refusal `cpu-unsupported` |

`--iommu-pt` adds `iommu=pt` when the `iommu=` key is absent or only `off`; any other `iommu=` value is `existing-value`. It prints "iommu=pt maps host devices 1:1 and weakens DMA isolation for the host; VFIO devices are still isolated" (O-8).

**Refusals from the backend, the places and the boot entries** (all exit 8, nothing changed):
- `backend`: `BootSnapshot.backend != "grubby-bls"`, that is, `BootSnapshot.reasons` is not empty; a `GRUB_ENABLE_BLSCFG` with another value than `true` is one of the reasons, a missing one is not (section 4.1). Its advice says which argument to set or remove "with the tool of the distribution" and names no grubby command: an ostree host never runs grubby [F: 2.6], and grubby skips an entry with `$kernelopts` [F: 2.1] (S2 review, V-01).
- `kernelopts`: an entry uses `$kernelopts`.
- `duplicate-args`: a touched key occurs more than once in a place or in any entry. grubby's `--remove-args key=value` removes only the first match [F: 2.2], so duplicates are not handled (SEC-10). A key that the plan does not touch may occur twice, as `console=` does on many hosts, because grubby leaves it alone (S2's open question, settled).
- `entries-differ`: a token to remove or replace is missing from some place or from some entry. Otherwise the undo would add it to places that never had it (SEC-10). Also, as root, in place of "restart pending": the default entry is known (`default_index`), and it does not have what the files have, that is, on AMD it holds `amd_iommu=off` or `iommu=off`, and on Intel it does not turn VT-d on, or lacks the `igfx_off` that a place has. A hand edit of `/etc/default/grub` leaves this state, because grub2-mkconfig does not rewrite BLS options [F: 2.4], and no number of restarts applies it (S2 review, V-02).
- `entry-value`: an entry, the rescue entry included, holds a token of a touched key that is not in the planned before-set, which is the set of that key's tokens in the world-readable inputs. Example: `/proc/cmdline` and both files have no `intel_iommu=`, but an older or the rescue entry has `intel_iommu=igfx_off`, or has `iommu=soft` with `--iommu-pt`. The ALL call would drop that value [F: 2.2] and the undo could not add it back, so the rollback would end `rollback-failed` (SEC-10).
- `package-manager`: section 5.1.

**The way out of an argument refusal** (S2 review, V-01 to V-03). Without `--iommu-pt`, `existing-value`, `duplicate-args`, `entries-differ` and `entry-value` list the settings that differ and name one command, the one that check #4 prints, made from fixed tokens only. After it and a restart the host is in a row above that has an answer [F: 2.2]:
- AMD: `sudo grubby --update-kernel=ALL --remove-args="..."` with each token to remove as often as the place (as root, or the entry) with the most copies has it, because a `key=value` there drops one match only.
- Intel, no `igfx_off` anywhere: the same command with the bare key `intel_iommu`, which drops every value, and with every copy of `iommu=off`; then a restart, and then `sudo bluevm-host setup-iommu`, whose change can be rolled back.
- Intel with `igfx_off` in any place (as root, or any entry): `--args="intel_iommu=on,igfx_off"`, which replaces every other value of the key, with every copy of `iommu=off` in `--remove-args`. No advice leads to a state without an `igfx_off` that was there, and the text says why: it keeps VT-d off for the integrated graphics, and some computers show no picture without it. Without root, an `igfx_off` that only a boot entry has stays unseen: setup-iommu refuses it as root (`entry-value`), but nothing guards a grubby command that the user runs by hand.
- `entries-differ` in place of "restart pending": the command that gives every entry what the files have, on AMD the first one, on Intel `--args="intel_iommu=on"` or, with `igfx_off`, the third one, each with every copy of `iommu=off` in `--remove-args`.

**`KernelArgsStep(add, remove, replaced)`**
- **snapshot:** per entry (keyed by its `kernel=` path) the argument list; the default index; the rescue entry (`/boot/vmlinuz-0-rescue-*`) if any; whether `/etc/kernel/cmdline` existed and its tokens; the `GRUB_CMDLINE_LINUX` tokens. When `/etc/kernel/cmdline` does not exist, also `seed`: the argument list of the newest entry, from which the ALL call creates the file before it applies the change [F: 2.1]; that is the entry `grubby --info=ALL` lists first, the one `FakeGrubby` seeds from (H-4 confirms the source on F45). The snapshot, `seed` included, is saved with the `snapshotted` status before the ALL call, so a crash at any later point leaves it on disk (T-NF-05). No file bytes are backed up.
- **apply:**
  1. `grubby --update-kernel=ALL [--remove-args="<remove>"] [--args="<add>"]`. grubby removes before adding, and adding `key=value` first drops every occurrence of `key` [F: 2.2], which is how `replaced` disappears. Tokens come from the fixed sets, so no user input reaches the argv.
  2. If a rescue entry exists: `grubby --update-kernel=<rescue kernel> --remove-args="<add>" --args="<remove and replaced tokens it had>"`. A non-ALL call touches neither `/etc/kernel/cmdline` nor `/etc/default/grub` [F: 2.1], so the rescue entry keeps the old arguments and is the named fallback (SEC-11).
  3. `restorecon` on `/etc/kernel/cmdline` and `/etc/default/grub` (mutating, inside the step), then `labeler.check`.
- **verify_applied:** every other pre-existing entry's multiset equals before − remove − replaced + add, each added token exactly once; the rescue entry equals before; the default index is unchanged; `/etc/kernel/cmdline` (grubby may seed it [F: 2.1]) and `GRUB_CMDLINE_LINUX` contain the added tokens and none of the removed or replaced ones; both labels are the policy default.
- **Stages** (T-NF-05). The parts are every pre-existing entry that still exists (the rescue entry included), `/etc/kernel/cmdline` and `GRUB_CMDLINE_LINUX`, each compared by the multiset of its tokens of the touched keys. A part's before stage is its recorded `before`; for a `/etc/kernel/cmdline` that did not exist before, it is "absent, or holding the touched-key tokens of `seed`", because the inverse ALL call brings a seeded file back to `seed` and only undo step 2 removes it. Its after stage is the before stage with the change applied (before − remove − replaced + add; for a seeded file, `seed` with the change applied). Both stages are computed from the record, so a crash before the `applied` save, which leaves no `after` on disk, still has them. They never coincide: a plan only adds a missing token or removes a present one, and `entries-differ` and `entry-value` give every entry, the newest one that `seed` comes from included, the planned before-set of the touched keys.
- **drift:** a part at neither stage, for example an added token missing or a touched key with another value. Entries that no longer exist are skipped (SEC-09); entries added after the change are not parts and never drift (undo removes the added tokens from them). A part at its before stage is already undone (section 5.5 rollback step 4), so the `off` → `on` and `igfx_off` replacements, whose `seed` holds the old `intel_iommu=` value, are not drift after a crash between undo steps 1 and 2.
- **preview_undo:** "Already undone" for a part at its before stage, except a seeded `/etc/kernel/cmdline` that still exists (section 5.5 rollback step 4). Its line shows what undo step 2 will find: the file's tokens with the inverse applied as the grubby call of undo step 1 applies it (minus the added tokens, plus the removed and replaced ones, as a multiset, where adding a `key=value` first drops every token of that key, as in apply step 1 [F: 2.2]; a file already at its before stage therefore keeps its multiset) are compared with `seed`. Equal is listed as "Remove /etc/kernel/cmdline (created by grubby during the change)", different as "Keep /etc/kernel/cmdline (changed since grubby created it)". A seeded file that is already gone is "Already undone" (R3-tests-NF-B). In the JSON preview the Remove line has the action `remove`, and the Keep line the action `ensure` with the params `{"undo": "keep"}` (section 5.5 rollback step 4; R4-S-10).
- **undo:**
  1. Unless every part is at its before stage and no entry added after the change holds an added token: `grubby --update-kernel=ALL [--remove-args="<add>"] [--args="<remove and replaced>"]`. On the rescue entry this changes nothing but order (re-adding a `key=value` first drops the same key). A rollback resumed after a crash that followed this call therefore makes no second grubby call.
  2. If `/etc/kernel/cmdline` did not exist before: when its tokens equal `seed` as a multiset, `HostWriter.remove()` it; when it is absent, nothing; otherwise (edited since, or seeded by grubby from a source other than the recorded one, H-4) leave it and add a note. This step runs whether or not step 1 made a call, so a crash between the inverse call and the removal is finished by running the rollback again, and a crash after the apply's ALL call but before the `applied` save still ends with the file removed (T-NF-05).
  3. `restorecon` and `labeler.check` on each of the two files that exists.
  No file is restored byte for byte, so the `/etc/kernel/cmdline` vs `/etc/default/grub` mtime order stays grubby's own [F: 2.3]. Argument order inside entries may differ after a rollback; every comparison uses multisets (DV-18).
- **verify_undone:** every pre-existing entry that still exists has its original multiset; entries added later contain none of the added tokens; both files have the touched keys as before; the seeded file is gone, or left by undo step 2 with its note.

**Recovery text**, generated from the actual sets (SEC-11). Example for an Intel add:

> If the computer does not start after the restart: 1. Show the GRUB menu, which Fedora hides: hold Shift, or press Esc repeatedly, right after the firmware logo. 2. Choose "<rescue title>"; it still uses the previous kernel parameters. Or select the normal entry, press e, delete "intel_iommu=on" from the line that starts with "linux", and press Ctrl+X. 3. After logging in, run "sudo bluevm-host rollback <txid>". 4. If bluevm-host or /var/lib/bluevm is gone, run instead: sudo grubby --update-kernel=ALL --remove-args="intel_iommu=on"

For removed tokens the text says "add \"iommu=off\" back to the line that starts with \"linux\""; without a rescue entry it says "No boot entry keeps the old parameters." Step 4 is the inverse ALL call of undo step 1, `grubby --update-kernel=ALL [--remove-args="<add>"] [--args="<remove and replaced>"]`, with an empty flag left out. `reboot_required=True`.

The step record stores `"recovery": {"text": <the text>, "inverse": ["grubby", "--update-kernel=ALL", ...]}` (strings only, validated on load, displayed and never executed). The text is printed as a result message after apply and by `history TXID`, and docs/BLUEVM-HOST.md lists the inverse command for every token combination the planner can produce, so the command survives an uninstall or a lost `/var/lib/bluevm` (SEC-20, sections 11.6 and 18).

**Failure in the middle.** grubby fails before changing anything: undo changes nothing, exit 6. grubby rewrites some entries and fails: undo runs the inverse ALL call and verifies (exit 6, or 7 with the grubby command to run by hand). A label failure: undo.

### 6.2 `setup-vfio` / `remove-vfio` (`vfio.py`, S5): the D-01 implementation

**Inspect.** `VfioSnapshot(devices, gpus, functions, connectors, iommu, boot, kernels, rescue, running, recorded_fallback, config, softdep_drivers, disk_free_boot, disk_free_state, holders, inventory)`.
- `running`: the running kernel from `/proc/sys/kernel/osrelease` (world-readable; what `uname -r` prints; validated like every kver, None when that fails, and then no kernel is excluded below). `recorded_fallback`: the `fallback` of the newest applied setup-vfio entry of the journal, which root reads too, so both runs plan the same kernels (sections 5.3 and 5.6; R5-S-04).
- `gpus = detect.gpus_from_devices(hostinspect.pci_devices(hostfs))`.
- `softdep_drivers`: per function in the slot, `modprobe -R <modalias>` (read-only; modalias validated) plus the module of the bound driver; `vfio_pci`, `vfio-pci` and `pci_stub` excluded; `-` compared as `_`; names must match `^[a-z0-9_-]{1,64}$`.
- `inventory = qemuhook.host_inventory(env.hostfs)` for the keyboard test below.
- `leftovers`: per installed kernel (the fallback included), `/boot/initramfs-<kver>.img.tmp` when `lstat` shows a root-owned regular file, with size and mtime (`/boot` is world-readable; SEC-03). The plan's notes list them ("The leftover %(path)s (%(size)s) of an interrupted dracut run is removed before the first rebuild"); when the plan has nothing to do, no step runs and nothing is removed, so the note gives the manual command instead ("Leftover %(path)s (%(size)s) of an interrupted dracut run; remove it with: pgrep -x dracut || sudo rm -f %(path)s"). They are not changes and not in the digest.

**Planner** `plan_setup_vfio(snapshot, gpu=None) -> Plan`. GPU selection: `--gpu`, or the only NVIDIA GPU; otherwise `gpu-ambiguous` (or `gpu-missing`) with the candidates. The functions are `gpu.functions`; the ids are their sorted `vendor:device` pairs, validated with `^[0-9a-f]{4}:[0-9a-f]{4}$`.

| Refusal | Condition |
|---|---|
| `iommu-off` | `iommu_state.group_count == 0` (run setup-iommu, then restart) |
| `iommu-group` | `gpu.iommu_status != IOMMU_READY`; the detail lists the peers from `gpu.problems` |
| `boot-vga` | a function in the slot has `boot_vga == 1` (make the integrated graphics the primary display) |
| `ids-shared` | a PCI device outside the slot has one of the ids (O-12) |
| `function-class` | a function is not display (0x03), audio (0x0403), USB (0x0c03) or serial bus (0x0c80) |
| `usb-input` | the inventory lists a keyboard below a USB function of the slot |
| `no-host-display` | no `connected` connector on a GPU outside the slot with a driver bound (connect the monitor to the motherboard output first; O-17) |
| `backend` | `boot.backend != "grubby-bls"` |
| `foreign-file` | either config file exists without the `# Managed by bluevm-host` header |
| `no-dracut` | `dracut` or `lsinitrd` missing or not trusted |
| `bad-tool-output` | `modprobe -R` printed a name that fails `^[a-z0-9_-]{1,64}$`, or a function's sysfs id or modalias failed validation |
| `disk-space` | `/boot` free (the `leftovers` counted as free, because the sweep below removes them first) < 1.2 × largest image + 16 MiB, or the state filesystem would keep less than max(1 GiB, 5 % of its size) after the backups (SEC-16) |
| `package-manager` | section 5.1 (also re-checked under the lock) |
| `fallback-default` | as root: the default boot entry is the rescue entry, or starts the kernel the plan keeps as the fallback. Advice: "Restart into the default boot entry, then run setup-vfio again", or for the rescue entry "Make a normal kernel entry the default boot entry, then run setup-vfio again" (R5-S-04) |
| `default-entry-unknown` | as root: the default boot entry cannot be read (`grubby --default-index` or `--info=ALL` failed, the index names no entry, or `/etc/default/grub` does not say `GRUB_DEFAULT=saved`; `default_index` None with its reason, section 4.1). Advice: "Check 'sudo grubby --default-index' and 'sudo grubby --info=ALL', then run setup-vfio again" (R6-H-02); in the last case, which these calls do not show, `default_advice` (section 4.1) and then to run setup-vfio again |

**Files** (byte-identical for the same input, newline-terminated; golden files in `tests/data/bluevm/vfio/`):
```
# Managed by bluevm-host. Run "bluevm-host remove-vfio" to undo.
# bluevm-format: 1
# GPU 0000:01:00.0: 0000:01:00.0 10de:2482, 0000:01:00.1 10de:228b
options vfio-pci ids=10de:228b,10de:2482
softdep nouveau pre: vfio-pci
softdep snd_hda_intel pre: vfio-pci
```
```
# Managed by bluevm-host. Run "bluevm-host remove-vfio" to undo.
# bluevm-format: 1
force_drivers+=" vfio-pci "
install_items+=" /etc/modprobe.d/bluevm-vfio.conf "
```

**Steps:** `FileStep` for each file (mode 0644; both directories must exist), then `InitramfsStep(kernels)` (derived). The plan shows the backup size (`backup_bytes`).

**Fallback entry (SEC-12).** The plan says whether a rescue entry with its own image exists. If it does, every installed kernel is rebuilt. If not and two or more kernels are installed, one kernel's image is left unchanged and the plan says so ("<kver> keeps its current image as a fallback; the GPU stays with the host driver when it boots"): the recorded fallback kernel of the newest applied setup-vfio entry of the journal while it is still installed and is not the running kernel, otherwise the oldest installed kernel that is not the running kernel (`running`, R5-S-04). The running kernel is never the fallback: setup-vfio normally runs from a boot of the default entry, where early binding has to take effect, and the default entry itself is root-only (section 4.1), so it cannot choose the changes (section 5.3). As root, the plan is refused with `fallback-default` when the default boot entry is the rescue entry or starts the chosen fallback kernel; this happens only when setup-vfio runs from a boot of another entry, or after the default entry was changed (R5-S-04). As root it is also refused with `default-entry-unknown` when the default entry cannot be read, with or without a fallback kernel: the rescue image is never rebuilt and a fallback kernel keeps its image, so without the default entry the plan cannot show that a normal boot gets early binding, and the refusal fails closed (R6-H-02). Neither refusal changes the digest, because root-only facts may only add refusals (section 5.3). With one kernel and no rescue entry the plan warns "No boot entry is left without early binding." The rescue image is never rebuilt. The record and its journal summary store `fallback` (S-NF-05): `"rescue"`, the kver left unchanged, or null when there is none; as root, a fallback kernel whose image already holds the configuration (lsinitrd, for example after a manual `dracut --regenerate-all`) is not a fallback, so `fallback` is null and the plan warns as for one kernel. `check` #5 reads it (section 4.2). The plan notes and docs/BLUEVM-HOST.md say that a fallback kernel lasts only until a kernel update removes it (dnf keeps `installonly_limit` kernels), after which `check` warns that no boot entry without early binding remains. Re-running setup-vfio from another boot leaves the recorded fallback kernel unchanged again; re-running it from a boot of the fallback kernel rebuilds that kernel, as check #5 advises when the default entry starts it, and the plan then names the next fallback or, as root, warns that none is left.

**Idempotency.** Both files current: only `initramfs:<kver>` changes with action `ensure`; at apply time a kernel whose image already holds the identical configuration (lsinitrd) is skipped and logged. As root, when both files are current and every image except the fallback already holds the identical configuration, the planner sets `plan.satisfied` and the command prints "Nothing to do" (section 5.3).

**`InitramfsStep(kernels)`**, one kernel at a time, the default kernel last; `env.check_cancel()` between kernels.
- **snapshot:** `FileState(image)` and `copy_out` to `initramfs/<kver>.img`. A kernel without an image is recorded with `before.exists=false` and still built.
- **apply:** first the leftover sweep (SEC-03), once per step: right after `hostinspect.package_managers(env)` reports no busy process (otherwise the step fails before anything changes, as in section 5.1), every `/boot/initramfs-<kver>.img.tmp` of an installed kernel, the fallback included, that `lstat` still shows as a root-owned regular file with an mtime more than 60 s before `env.clock()` is removed with `HostWriter.remove` (allowlisted, section 5.2). The age test is one pure function, `vfio.leftover_stale(mtime, now)` (`mtime` in epoch seconds from `lstat`, `now` the aware datetime from `env.clock()`; true when `mtime < now.timestamp() − 60`), shared with undo rule 6 and tested at its boundaries with explicit values (R2-tests-NF-B). Each removal is logged and added to the step's `leftovers` list in the record; it is never undone. setup-vfio and remove-vfio both run it, so a temp file left by a crash and kept by `--abandon` is gone before the next build. Then per kernel `dracut --force <image> <kver>` (kver validated, never starting with `-`), timeout 900 s; the per-kernel status `applying` is saved with `store.save` before the call and becomes `applied`, with `after`, only after the call succeeded (S-R2-02). dracut builds `<image>.tmp` and renames it; if the rename fails it deletes the image [F: 3.2]; undo restores the backup.
- **verify:** `lsinitrd -f /etc/modprobe.d/bluevm-vfio.conf <image>` prints exactly the file's bytes; `lsinitrd -f /etc/cmdline.d/20-force_drivers.conf <image>` contains `rd.driver.pre=vfio-pci` or `rd.driver.pre=vfio_pci`; the listing contains `vfio-pci.ko` with any compression suffix.
- **undo**, per kernel (SEC-09, SEC-12), after the builder check (R1-SEC-NF-03): before `undo()` or `after_undo_all()` acts on a kernel (rules 3–6 and the rebuilds below), the step scans `hostinspect.package_managers(env).busy` again. While a `dracut` or `kernel-install` process is busy (an administrator's own build, which the rpm lock does not stop), it waits, polling with `env.sleep(1)`, at most `BUILDER_WAIT_SECONDS` (300 s) per undo by `env.monotonic()`. A builder still busy at the deadline leaves that kernel and every later one untouched: per-kernel status `undo-failed`, no restore, no `.tmp` removal and no dracut of its own. The restore or rollback then ends `restore-failed` or `rollback-failed` (exit 7) with these manual steps: wait until `pgrep -x dracut` and `pgrep -x kernel-install` print nothing, then run `sudo bluevm-host rollback TXID` again; or, per kernel, `pgrep -x dracut || sudo rm -f /boot/initramfs-<kver>.img.tmp` followed by its `cp` or `dracut --force` command. The rules:
  1. Kernel gone (`kernel_present` false): status `gone`; nothing.
  2. Image sha256 equals `before.sha256`: nothing.
  3. A backup exists and the image equals `after.sha256`, or `after` is unknown because the step was interrupted while applying (only this step's dracut can have written it while the lock and the rpm lock were held): restore the backup with `atomic_copy_in`.
  4. No image before, no backup, image equals `after.sha256`: remove it (this step built it).
  5. Otherwise (rebuilt by someone else, or backup pruned): queue a regeneration.
  6. In every case, remove a leftover `<image>.tmp` that is a root-owned regular file in one of two cases. (a) This step's own `dracut` call for the kernel left it: the undo finds the per-kernel status `applying`, which is saved before the call and replaced only after the call succeeded, so the call failed, timed out or was cut short by a crash. That call has ended: in this run the Runner reaped it, or killed its process group at the timeout, and after a crash this run holds the setup lock that the orphan inherited (section 5.1). With the builder check above finding no busy builder, nothing is writing the file, so its mtime does not matter (S-R2-02). For such a kernel this removal comes first, before the undo writes any other status for it, so a crash during its undo leaves `applying` for the next run. (b) Any other one only when its mtime is later than the record's creation minus 60 s and `vfio.leftover_stale(mtime, env.clock())` holds (the age test of the apply sweep, so no build that the scan missed is still writing it). Every other temp file is left, and the result names it with `pgrep -x dracut || sudo rm -f <path>`; the next setup-vfio or remove-vfio sweeps it (SEC-03, R1-SEC-NF-03).
- **Kernels installed after the change** (S-NF-04): before the first undo, the step lists every installed kernel that is not in its `kernels` and whose image disagrees with the configuration state the undo restores (lsinitrd finds `/etc/modprobe.d/bluevm-vfio.conf`: for a setup-vfio step it must not; for a remove-vfio step it must). Each gets the per-kernel status `added-after`, saved with `store.save` before any undo, and is queued for regeneration. `preview_undo` lists them ("Rebuild %(kver)s (installed after the change)"), and `drift` ignores them. The rescue image is never listed.
- **after_undo_all:** once the config files are undone, rebuild the queued kernels (rule 5 and `added-after`) that are still present.
- **verify_undone:** every recorded kernel that still exists matches its `before` (sha256 when restored, configuration state when regenerated); every `added-after` kernel's image matches the restored configuration state; for a setup-vfio step, no installed image except the rescue image holds `/etc/modprobe.d/bluevm-vfio.conf`. Problems give `rollback-failed` (or `restore-failed`) with the `dracut --force` manual steps.

**`remove-vfio`** is its own transaction, so it works without history: `FileStep(remove=True)` for each file with the blueVM header, then `InitramfsStep(all installed kernels, mode="regenerate")` with backups. The changes are `file:<path>` `remove` for each existing headered file and `initramfs:<kver>` `ensure` with params `{"vfio": false}` for every installed kernel (world-readable facts, section 5.3). A foreign file is refused. As root, neither file and no image that holds the configuration sets `plan.satisfied` ("Nothing to do"). It is an emergency exit under the open-record rule and can be rolled back; its rollback restores the files and the backups and rebuilds the `added-after` kernels with the configuration.

**Notes of remove-vfio and of a setup-vfio rollback** (O-W17; R4-S-03, R4-tests-NF-09). The plan of remove-vfio and the preview of the rollback of a setup-vfio that created the configuration files (section 6.5) print, besides "Restart required.": "After the restart the GPU goes back to its host driver, and blueVM VMs that use it will not start until setup-vfio runs again and the host restarts." and "A VM whose GPU hostdevs still say managed='yes' may instead make libvirt take the card from its host driver when it starts; 'bluevm-host check' lists such VMs under domain-guard." (R5-tests-F-05). Both are static texts: neither command asks libvirt. Their producers (R5-tests-F-03): the `plan()` of remove-vfio (section 13, operation module interface) adds both to `plan.notes`, and `InitramfsStep.undo_notes()` (section 5.4) returns both for a setup-vfio step whose plan created a configuration file, so that its rollback removes it. The planner records this in the step as `config_created` (a boolean in the record, validated on load). For a setup-vfio step without it, such as a re-run that found both files current and only rebuilt images, the rollback leaves both files in place, so the step returns the neutral note "The configuration files stay. After the restart, 'bluevm-host check' shows which driver the GPU has." instead (R6-H-07). For `mode="regenerate"` it returns none, so the rollback preview of section 5.5 step 4 carries the two notes only for a setup-vfio record that created the files. Notes are not part of the digest.

**`--abandon` of a setup-vfio or remove-vfio record** lists, among its manual steps, every leftover `/boot/initramfs-<kver>.img.tmp` as `pgrep -x dracut || sudo rm -f /boot/initramfs-<kver>.img.tmp` (SEC-03); the next setup-vfio or remove-vfio removes it anyway.

**Notes printed after apply**
- "Restart to bind 0000:01:00.0 and 0000:01:00.1 to vfio-pci. Until then the GPU stays with %(driver)s and blueVM VMs that use it will not start."
- "The integrated GPU, the boot disk, the rescue boot entry and the kernel command line are not changed."
- With a fallback kernel (S-NF-05): "%(kver)s keeps the host driver as a fallback until a kernel update removes it; 'bluevm-host check' warns when no such boot entry remains." Without any fallback: "No boot entry is left without early binding."
- Until H-9 is verified: "Keep the monitor on the motherboard output. If the firmware ever makes the NVIDIA card the primary display (for example after a CMOS reset), this host may show no picture; keep another way to log in, such as SSH, and run 'sudo bluevm-host remove-vfio' there." After H-9 the tested GRUB escape is printed instead (SEC-21).
- `reboot_required=True`.

The GUI does not offer setup-vfio until H-9 is recorded as verified in PROGRESS (`hostclient.GUI_ACTIONS["setup-vfio"] = False` until then; DV-19).

**Provider** `check_gpu_binding(env, conn)` implements check 5 of section 4.2.

### 6.3 `install-hooks` / `remove-hooks` (`hooks.py`, S7)

**Inspect.**
- `HookState(readable, exists, ours, hook_format, sha256, mode, uid, context_ok, strays)`, read with the strict HostFS methods; `strays` are executable `.bluevm-*` files in `qemu.d`.
- The packaged source at `env.packaged_hook_path` must start with `#!/usr/bin/python3 -IB\n# bluevm-hook-format: 1\n` and contain `HOOK_FORMAT = 1`; otherwise `bad-package`.
- `libvirt_version` (`virtqemud --version` through the Runner), `service_state` of `virtqemud.service` and `libvirtd.service`, `hook_exec_access` and `selinux_state`, the ledgers (root; read without `hugepages.lock`, section 2), and the trust of `env.code_dir` and `env.packaged_hook_path` (`hostrun.code_trusted`, section 3.1).

**Refusals:** `no-libvirt` (missing or older than 6.5.0); `foreign-hook` (file at `qemu.d/bluevm` without `# bluevm-hook-format:`); `unsafe-path` (`/etc/libvirt/hooks` or `qemu.d` is a symlink or not a directory); `bad-package`; `selinux-hook-denied` (the access decision denies a required permission and the denying domain is not permissive; SEC-05); `selinux-hook-unverified` (`verified` is false and `selinux-hook-denied` does not apply: the exec would enter a domain other than `virtqemud_t`, whose other accesses bluevm-host cannot check, with no denial or with denials only in permissive domains, section 4.1 step 4; whether such a policy may ever be accepted is part of O-16; R1-SEC-NF-01), and also when no decision can be read (`hook_exec_access` returns None) while `selinux_state()` is `"enforcing"` or `"permissive"`; with SELinux `"disabled"` a None decision gives no SELinux refusal (section 4.1 step 4; S-R3-01); `from-source-required` (the code directory is not root-owned all the way up and `--from-source` was not given; SEC-17).

**Steps**
1. `DirStep("/etc/libvirt/hooks", 0o755)` if missing; 2. `DirStep("/etc/libvirt/hooks/qemu.d", 0o755)` if missing.
3. `FileStep(remove=True)` for each stray (backed up).
4. `FileStep("/etc/libvirt/hooks/qemu.d/bluevm", packaged_bytes, mode=0o755)`, create or update (an update keeps the old bytes as a backup). HostWriter stages it in `/etc/libvirt/hooks` (section 5.2).
5. `ServiceReloadStep(["virtqemud.service", "libvirtd.service"])`, derived, only for active units.

**Changes** (world-readable facts only, section 5.3; T-02). Everything below `/etc/libvirt` is root-only, so every change is an `ensure`: `dir:/etc/libvirt/hooks` and `dir:/etc/libvirt/hooks/qemu.d` `ensure` `{"mode": 493}`; `strays:/etc/libvirt/hooks/qemu.d` `remove` `{"pattern": ".bluevm-*"}`; `file:/etc/libvirt/hooks/qemu.d/bluevm` `ensure` `{"sha256": <packaged>, "mode": 493}`; `service-reload` `reload` `{"units": ["virtqemud.service", "libvirtd.service"]}`. The stray paths and the current hook state go into `details` only. Root builds steps 1–5 from the actual state (a `DirStep` only for a missing directory, one `FileStep(remove=True)` per stray found, the hook `FileStep` as create or update, the reload only for active units). As root, a current hook, both directories present and no strays set `plan.satisfied` ("Nothing to do"). The record stores `from_source` and the packaged sha256.

**Checks after apply.** `labeler.check` on the hook (policy default `virt_hook_t`). The self-test runs `Runner.run([HOOK_PATH, "--self-test"])` (the explicit allowed argv, section 5.1): exit 0 and one JSON line with `"hook_format": 1`, the page sizes and an inventory summary. A failed self-test fails the step and the whole transaction is undone. Inventory errors only add a warning to the result.

**Reload.** `systemctl try-reload-or-restart` uses `ExecReload` (SIGHUP) [F: 4.8]. If H-12 shows that only a restart picks up the hook, the step switches to `try-restart`, and then (SEC-33) refuses `vm-starting` while a blueVM ledger is `starting` or `allocating`, and warns that a start, save or migration in progress on another VM can fail. Running VMs survive either way, because the hook exits 0 on `reconnect`.

Note after apply: "The hook only acts on VMs with blueVM metadata. libvirt picks it up after the reload; running VMs keep running."

**`remove-hooks`** (an emergency exit under the open-record rule):
1. `FileStep(remove=True)` for our hook (a foreign file is refused) and for each stray.
2. `DirStep` removal of the two directories, only if a blueVM record shows that blueVM created them and they are empty.
3. `ServiceReloadStep`, derived.
Changes: `file:/etc/libvirt/hooks/qemu.d/bluevm` `remove`; `strays:/etc/libvirt/hooks/qemu.d` `remove` `{"pattern": ".bluevm-*"}`; `dir:/etc/libvirt/hooks/qemu.d` and `dir:/etc/libvirt/hooks` `remove` `{"when": "created-by-bluevm-and-empty"}`; `service-reload` as above. As root, nothing to remove sets `plan.satisfied`. It never refuses because of ledgers. As root it warns per VM ledger: "VM %(name)s is running with %(pages)d huge pages added by the hook; after it stops, run 'bluevm-host hugepages free --stale'." The ledgers are read without `hugepages.lock`; only afterwards are the names resolved through `env.connect()` under `env.call_with_deadline` when possible, else the UUID is shown (the hook-lock rule of section 2, SEC-06). The legacy `/etc/libvirt/hooks/qemu` is never touched.

**Providers:** `check_host_devices`, `check_domain_guard`, `check_hook`, `check_selinux_hooks` (checks 6–9 of section 4.2).

### 6.4 `hugepages status | alloc | free` (`hugepagecmd.py`, S8)

These change only runtime state, which a restart clears, so they are not `TxStore` transactions. Their record is the manual ledger `/run/bluevm/hugepages/manual-<page_kib>.json` (section 7.5); their rollback is `hugepages free`. They use the hook's engine: `qemuhook.alloc_manual`, `free_manual` and `release_stale`.

**`status`** (read-only): every pool size with nr, free, resv, surplus, persistent (nr − surplus) and overcommit; MemTotal and MemAvailable; the hugetlbfs mounts. As root also the ledgers with uuid, VM name, page size, needed, added, state and age; the ledgers are read without `hugepages.lock`, and only afterwards are the names resolved through `env.connect()` under `env.call_with_deadline` (best effort; the UUID when unreachable or timed out; section 2, SEC-06); unknown-format ledgers are listed as foreign, unreadable files as corrupt (neither is ever deleted, SEC-20). JSON available.

**`alloc (--profile P | --gib N) [--page-size S]`**
- Plan: "Reserve %(pages)d pages of %(size)s (%(gib)d GiB) now; the host keeps about %(left)s available (minimum %(floor)s)". Digest params `{page_kib, pages}`. A warning when the host would keep less than `plan.HOST_RECOMMENDED_GIB`.
- Refusals: `page-size-unsupported`; `no-hugetlbfs-mount` (1G without a mount); `host-too-small` and `low-memory` (same thresholds as the hook, numbers shown); `manual-exists`.
- Apply (root, confirmed, under the signal guard): `alloc_manual()` with the hook's lock (60 s, exit 11): write-ahead ledger `allocating`, write the persistent count, read back, compact and retry once; a shortfall restores the previous count, deletes the ledger and exits 6 ("could only reserve %(got)d of %(wanted)d pages"); success saves `allocated`.

**`free`**
- Plan: "Return %(pages)d pages reserved by 'bluevm-host hugepages alloc'" per manual ledger.
- Refusal `vm-starting` (SEC-06) while a VM ledger of that page size is `starting` or `allocating` and younger than `STALE_STARTING_SECONDS`: the starting VM may rely on these pages.
- Apply: `free_manual()` with the `releasing` state machine (section 7.4). Pages that existed before blueVM and pages added for running VMs are never freed.

**`free --stale`** (SEC-06): libvirt is queried with no blueVM lock held, because libvirt holds the domain lock while it runs the hook:
1. As root, read the VM ledgers and remember their content.
2. `T = env.boottime()`; `active = {uuid of every running domain}` from `env.connect()` (always `qemu:///system`); the connect and the domain query each run through `env.call_with_deadline(fn, LIBVIRT_DEADLINE_SECONDS)` (SEC-18). Unreachable or `LibvirtTimeout`: refusal `libvirt-unreachable`, nothing changed.
3. Under `hugepages.lock`: release (state machine of section 7.4) only ledgers that are unchanged since step 1, were created before `T`, are `running` or `releasing` (or `starting`/`allocating` and older than `STALE_STARTING_SECONDS`), and whose uuid is not in `active`.
No libvirt call, prompt or output happens while `hugepages.lock` is held (the hook-lock rule of section 2); a test with a fake connection that raises under the lock enforces it, here and for `status`, `alloc`, `free`, `remove-hooks` and check #11.

**Providers:** `check_hugetlbfs` and `check_hugepages_capacity` (checks 10 and 11 of section 4.2). `HOOK_CODE_TEXT` maps every hook message code to a translated `_()` text with `%(name)s` placeholders.

### 6.5 `history` and `rollback` (`txncmd.py`, S3)

**`history`** prints TXID, OPERATION, STATE, CREATED and REBOOT, as root from `store.entries()` (the records plus the journal-only entries) and otherwise from `journal.json` (`store.journal()`, section 5.6), so a crashed, failed, rolled-back or abandoned transaction shows its real state (S-NF-03); the states `interrupted`, `lost` and `invalid` are listed as such, as root and unprivileged alike (R1-tests-NF-D). REBOOT is `pending` for each entry that `txn.restart_pending()` returns, `applied` or `rolled-back` (section 5.6; R5-S-01, R6-T-01). `history TXID` as root also shows the steps, hashes before and after, backups with sizes, `pruned` markers, `added-after` kernels, the kernel-argument recovery text with its inverse command (section 6.1) and log paths. JSON available.

**`rollback`** follows section 5.5. Its preview lists the inverse changes and the notes that the steps' `undo_notes()` return (section 5.5 step 4), for a setup-vfio record those of section 6.2 on what the restart does (R5-tests-F-03, R6-H-07), for example for a setup-vfio that created the configuration files:
```
Remove /etc/dracut.conf.d/bluevm-vfio.conf
Remove /etc/modprobe.d/bluevm-vfio.conf
Restore /boot/initramfs-7.2.11-300.fc45.x86_64.img from the backup taken on 2026-12-21 (byte-exact)
Rebuild /boot/initramfs-7.2.12-300.fc45.x86_64.img (installed after the change)
Skip 7.2.9-300.fc45.x86_64 (kernel removed since the change)
Restart required.
After the restart the GPU goes back to its host driver, and blueVM VMs that use it will not start until setup-vfio runs again and the host restarts.
A VM whose GPU hostdevs still say managed='yes' may instead make libvirt take the card from its host driver when it starts; 'bluevm-host check' lists such VMs under domain-guard.
```

**Provider** `check_transactions` (check 1 of section 4.2).

---
## 7. The libvirt hook: `virtinst/bluevm/qemuhook.py` (S6)

### 7.1 Form and constants

One Python 3 file, standard library only. bluevm-host imports it as `virtinst.bluevm.qemuhook`; `install-hooks` copies the same bytes to `/etc/libvirt/hooks/qemu.d/bluevm` (root:root, 0755, policy label `virt_hook_t`). It starts:

```python
#!/usr/bin/python3 -IB
# bluevm-hook-format: 1
# blueVM libvirt qemu hook. Installed by "bluevm-host install-hooks" as
# /etc/libvirt/hooks/qemu.d/bluevm; remove it with "bluevm-host remove-hooks".
# Standard library only. It never calls libvirt and never writes to stdout.
```

`-I` isolates it from `PYTHON*` variables and the user site; `-B` keeps it from writing bytecode from `virtqemud_t` (SEC-28). libvirt passes a minimal environment with `LC_ALL=C` [F: 4.6].

```python
HOOK_FORMAT = 1
LEDGER_FORMAT = 1
BLUEVM_XMLNS = "urn:bluevm:libvirt:domain:1.0"     # test: == profile.BLUEVM_XMLNS
HOST_MIN_KIB = 4 * 1024 * 1024                     # test: == plan.HOST_MIN_GIB GiB
HOST_RECOMMENDED_KIB = 6 * 1024 * 1024             # test: == plan.HOST_RECOMMENDED_GIB GiB; warnings only
MIN_AVAILABLE_AFTER_KIB = 2 * 1024 * 1024          # O-4
QEMU_OVERHEAD_KIB = 512 * 1024
STALE_STARTING_SECONDS = 900
LOCK_TIMEOUT_SECONDS = 60
STARTED_LOCK_TIMEOUT_SECONDS = 5
MAX_XML_BYTES = 8 << 20
RUN_DIR = "/run/bluevm"
LEDGER_DIR = RUN_DIR + "/hugepages"
LOCK_PATH = RUN_DIR + "/hugepages.lock"
GPU_DRIVERS = frozenset(["nouveau", "nvidia", "nova_core", "amdgpu", "radeon", "i915", "xe"])
HANDLED = frozenset([("prepare", "begin"), ("started", "begin"), ("release", "end")])
TEST_ENV_VARS = ("VIRTINST_TEST_SUITE", "PYTEST_CURRENT_TEST")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
BDF_RE = re.compile(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]$")
```

### 7.2 Public API

```python
class HookError(Exception):  # .code, .fields; message() renders MESSAGES[code] (English, one line)
class Pool:                  # nr, free, resv, surplus, overcommit; persistent = nr - surplus
class DomainInfo:            # name, uuid, uses_hugepages, memory_kib, page_kib (None = default),
                             # overhead_kib, pci_hostdevs [(bdf, origin, managed)], usb_hostdevs
                             # [(vendor, product, bus, device)], block_sources [(path, origin)],
                             # scsi_sources [(adapter, bus, target, unit)], dir_sources [(path, readonly)],
                             # volume_sources [(pool, volume)] (R6-H-03), unchecked [(what, origin)],
                             # unverified [(what, origin)]  (S-NF-01)
# readers: any object with exists(p), read_text(p, default=None), listdir(p), resolve(p)
def parse_meminfo(text) -> dict
def read_meminfo(reader) -> dict; def read_pools(reader) -> dict; def hugetlbfs_mounts(reader) -> list
def to_kib(value, unit) -> int                      # libvirt unit table; ceil for byte units
def pages_needed(memory_kib, page_kib) -> int       # ceil division
def find_marker(data) -> "True | False | None"      # bounded pull parse, 7.3 step 6
def parse_domain(data) -> DomainInfo                # raises HookError("bad-xml" | "unsupported-memory")
def overhead_kib(domain) -> int
def capacity(meminfo, pool, needed, page_kib, overhead_kib, pending=0) -> dict
class PoolIO: ...                                   # 7.6
class Ledger: ...                                   # 7.5
def host_inventory(reader) -> HostInventory         # 7.7
def classify_sources(domain, reader) -> dict        # path -> SourceInfo
def guard_domain(domain, inventory, functions, sources) -> list   # pure; list of HookError
def prepare_pages(domain, io, ledger, log) -> dict
def mark_started(uuid, ledger, log) -> None
def release_pages(key, io, ledger, log) -> dict
def alloc_manual(io, ledger, page_kib, pages, log) -> dict
def free_manual(io, ledger, page_kib, log) -> dict
def release_stale(io, ledger, candidates, log) -> list
def self_test(io, out) -> int
def run_hook(argv, stdin, io=None, ledger=None, log=None) -> int
def main() -> int
```

### 7.3 Dispatch (`run_hook`)

1. `argv[1:] == ["--self-test"]` (libvirt never passes it): one JSON line to the original stdout, `{"hook_format": 1, "python": "<version>", "page_sizes_kib": [...], "default_page_kib": N, "inventory": {"storage_pci": [...], "input_pci": [...], "keyboards": N, "errors": [...]}}`, exit 0. Reads only.
2. `len(argv) < 4`: exit 0.
3. `name, op, subop = argv[1:4]`. Drain stdin completely (libvirt never sees EPIPE), keep at most `MAX_XML_BYTES`, set `oversize` when the input was longer.
4. `(op, subop)` not in `HANDLED`: exit 0 without output and without constructing syslog, `PoolIO` or `Ledger` (T-18). This covers `reconnect`, `attach`, `migrate`, `restore`, `stopped` and anything new; a failing `reconnect` hook kills the running QEMU, and for `migrate`/`restore` an empty stdout keeps the XML [F: 4.3].
5. Pre-filter: `BLUEVM_XMLNS.encode()` not in the data: exit 0.
6. Marker (SEC-32): `find_marker(data)` feeds the retained bytes to `xml.etree.ElementTree.XMLPullParser(events=("start",))` and returns True as soon as a `{urn:bluevm:libvirt:domain:1.0}vm` element starts at depth 3 below `metadata` below the root `domain`; False when the parse ends without it; None when the data contains `<!DOCTYPE` or `<!ENTITY`, or the parser fails before the marker. libvirt never emits a DTD.
   - False: exit 0. None: log "cannot tell whether %(name)s is a blueVM domain; not handled" and exit 0, so a foreign domain that only mentions the URI is never blocked.
   - True with `oversize`, or a later parse failure: `HookError("bad-xml")`, exit 1 at prepare, exit 0 at started and release.
7. `parse_domain(data)`:
   - The root tag must be `domain`. The UUID is `./uuid`, lowercased, matching `UUID_RE`, else `bad-xml`.
   - Memory is `./memory` converted with `to_kib(text, unit or "KiB")` (libvirt writes `unit='KiB'`; virtinst writes no unit).
   - `uses_hugepages` when `./memoryBacking/hugepages` exists. More than one `<page>` or any `<page nodeset=...>` gives `unsupported-memory`; one `<page>` sets `page_kib`. `./maxMemory` or `./devices/memory` gives `unsupported-memory` (no hotplug).
   - PCI functions from `./devices/hostdev[@mode='subsystem'][@type='pci']/source/address`, `./devices/interface[@type='hostdev']/source/address[@type='pci']` and `./devices/disk[@type='nvme']/source[@type='pci']/address` (origin `disk nvme`: libvirt takes the whole NVMe controller for such a disk, and detaches it from its host driver when the source is managed; S-NF-01), formatted `"%04x:%02x:%02x.%x"` from integers. Each carries `managed`, true only when its element (the `hostdev`, the `interface` or the `nvme` disk's `source`) says `managed='yes'`; the guard does not use it, check #7 does for `hostdev` and `interface` elements and leaves `nvme` sources out (section 4.2; R4-S-03, R5-S-06).
   - USB from `./devices/hostdev[@type='usb']/source` (`vendor/@id`, `product/@id`, `address/@bus`, `address/@device`).
   - Block sources: `./devices/disk[@type='block']/source/@dev`; `./devices/disk[@type='file']/source/@file` when it starts with `/dev/`; `./devices/hostdev[@mode='capabilities'][@type='storage']/source/block`; `./devices/filesystem/source/@dev`. SCSI: `./devices/hostdev[@type='scsi']/source` with `adapter/@name` and `address` (iSCSI sources are skipped). Shares: `./devices/filesystem[@type='mount']/source/@dir` with `readonly`.
   - `disk[@type='volume']` and network disks go to `unchecked`: the hook cannot resolve a pool volume without libvirt (documented gap, section 7.7). A volume source's `source/@pool` and `source/@volume` also go to `volume_sources`, which `check` resolves through libvirt (section 4.2 check #7; R6-H-03).
   - Fail closed (S-NF-01): a `disk` whose `type` is not `file`, `block`, `nvme`, `volume` or `network` (for example `dir`, `vhostuser` or `vhostvdpa`), an `nvme` disk without a `source[@type='pci']/address`, and a `hostdev` whose (`mode`, `type`) is not (subsystem, pci), (subsystem, usb), (subsystem, scsi) or (capabilities, storage) (for example (capabilities, misc), which passes a host character device, or (subsystem, mdev)) go to `unverified`, which the guard refuses with `guard-unverified`.
   - `overhead_kib = QEMU_OVERHEAD_KIB + Σ video model vram/ram/vgamem/vram64 + Σ shmem size` (SEC-07).
8. Act:
   - **prepare:** `inventory = host_inventory(io)`, `functions = {bdf: io.pci_function(bdf)}`, `sources = classify_sources(domain, io)`, `errors = guard_domain(...)`. Any error: print the first as `blueVM hook: <message>` on stderr, log all, exit 1. Then `prepare_pages()` when `uses_hugepages`. A `HookError` prints and logs and exits 1; any other exception becomes `HookError("internal", error=<class and text>)` and exit 1.
   - **started:** `mark_started()`; always exit 0, errors only logged.
   - **release:** `release_pages(uuid)`; always exit 0 (libvirt ignores the status anyway [F: 4.3]).
9. Logging: `syslog.openlog("bluevm-hook", syslog.LOG_PID, syslog.LOG_DAEMON)`, INFO for successes, ERR for failures. Every handled operation of a blueVM domain logs at least one line, so `journalctl -t bluevm-hook` shows each prepare that ran (H-10; R4-tests-NF-02). VM names and paths are escaped (`\xNN` for control characters, SEC-24) before formatting. Error text goes only to stderr, which libvirt includes in the error it returns to the client [F: 4.5]. The default logger is created only for a handled operation (after step 4); while a `TEST_ENV_VARS` name is set it raises `HookTripwire` (a `RuntimeError`, section 2.1) instead of opening syslog, like `PoolIO` and `Ledger` (T-NF-08). Tests inject a list logger, the runtime proof (section 7.9 #2) and the flow test (section 12.5 step 6) included.

### 7.4 Page math and the ledger state machines

Kernel semantics: reading `nr_hugepages` returns persistent plus surplus pages; writing it sets the persistent count. All arithmetic therefore uses `persistent = nr − surplus` (T-06).

- `page_kib = domain.page_kib or io.default_page_kib()` (`Hugepagesize` from `/proc/meminfo`, because the profile emits `<hugepages/>` without a size).
- `needed = pages_needed(memory_kib, page_kib)`: 24 GiB at 2048 KiB is 12288 pages; 16 GiB is 8192; 24 GiB at 1 GiB is 24.
- "Available" in the pool is `free − resv`: reserved but not yet faulted pages are not free.

`prepare_pages(domain, io, ledger, log)`:
```text
size = page_kib; check size in io.page_sizes()            else HookError page-size-unsupported
if size != io.default_page_kib() and not io.hugetlbfs_mounted(size):  HookError no-hugetlbfs-mount
needed = pages_needed(domain.memory_kib, size); over = domain.overhead_kib; mem = io.meminfo()
if mem.MemTotal - needed*size - over < HOST_MIN_KIB:       HookError host-too-small (numbers, floor)
with ledger.lock(LOCK_TIMEOUT_SECONDS):                     # timeout -> HookError lock-timeout
    old = ledger.load(uuid)
    if old: _release_entry(old)                             # an earlier run never reached release
    pool = io.read_pool(size); P = pool.persistent
    pending = ledger.pending_need(size, exclude=uuid)
    shortfall = max(0, needed + pending - (pool.free - pool.resv))
    entry = {format, kind: "vm", uuid, page_kib: size, needed, added: 0, persistent_before: P,
             target: P, state: "starting", created: boottime, updated: boottime}
    if shortfall == 0: ledger.save(entry); return {"added": 0}
    if mem.MemAvailable - shortfall*size - over < MIN_AVAILABLE_AFTER_KIB:
                                                            HookError low-memory (nothing changed)
    target = P + shortfall
    ledger.save(entry | {state: "allocating", added: shortfall, target})       # write-ahead
    try:
        io.set_persistent(size, target); pool = io.read_pool(size)
        if pool.persistent < target:
            io.compact()                                    # once; never drop_caches
            io.set_persistent(size, target); pool = io.read_pool(size)
        ok = pool.persistent >= target and pool.free - pool.resv >= needed + pending
    except OSError as e: ok, cause = False, e
    if not ok:
        io.set_persistent(size, P); restored = io.read_pool(size).persistent   # give partial pages back
        ledger.delete(uuid)
        HookError alloc-failed (got, wanted) | pool-write-failed (errno) | restore-incomplete
    ledger.save(entry | {state: "starting", added: shortfall, target})
```

`_release_entry(entry)` / `release_pages(key)` / `free_manual()`, always under the lock (T-06):
```text
size = entry.page_kib; P = io.read_pool(size).persistent
protected = ledger.protected_pages(size, exclude=key)      # Σ added of every other ledger, any state
if entry.state == "releasing":                             # an earlier release was interrupted
    target = max(entry.target, protected)                  # never below other ledgers' pages (T-NF-04)
    if P <= target:                  ledger.delete(key); return           # the write happened, or nothing is ours
    if P != entry.pool_at_release:   log "pool changed meanwhile; not freeing"; ledger.delete(key); return
                                                           # the write did not happen: do it once
else:
    added = entry.added
    if entry.state == "allocating":                        # crash between write-ahead and confirm
        added = max(0, min(added, P - entry.persistent_before))
    if added == 0: ledger.delete(key); return
    target = max(P - added, protected)
    ledger.save(entry | {state: "releasing", pool_at_release: P, target})     # write-ahead
io.set_persistent(size, target)
if io.read_pool(size).nr > target: log "pages still in use; the kernel frees them as surplus"
ledger.delete(key)
```
- Pages that already existed (manual, boot-time, other VMs) are used but never freed by this VM's release; `protected` keeps another ledger's pages even if someone lowered the pool by hand. That holds in the `releasing` branch too: after a release that wrote its target and died before `ledger.delete`, a same-size allocation (24 GiB is 12288 pages both for a VM and for `hugepages alloc --profile default`) can bring the pool back to `pool_at_release`, and the stale release then frees nothing that ledger added (T-NF-04).
- libvirt runs `release end` after a failed prepare [F: 4.4]; because a failed prepare deletes its ledger, that release frees nothing.
- When the pool is lowered while pages are in use, the kernel turns them into surplus and frees them on release [F: 5.3].
- A lock timeout at release logs, keeps the ledger and exits 0; `hugepages free --stale` cleans up later.

`mark_started(uuid)` takes the lock with `STARTED_LOCK_TIMEOUT_SECONDS` (libvirt holds the domain lock meanwhile), sets `state="running"`, and on timeout only logs; the ledger then stays `starting`, stops counting as pending after `STALE_STARTING_SECONDS`, and release still frees it (SEC-29).

`alloc_manual()` uses the same write-ahead scheme with key `manual-<page_kib>`: `allocating` (persistent_before, target) before the write, `allocated` after a verified write, restore and delete on shortfall (T-05).

### 7.5 Ledger and lock (`/run/bluevm`)

- `Ledger(root="/", trusted_uid=0, monotonic=time.monotonic, sleep=time.sleep, boottime=_boottime)` derives every path from `root` and raises at once when `root` resolves to `/` while a `TEST_ENV_VARS` name is set (T-03).
- `ensure_dirs()` creates `RUN_DIR` (0755) and `LEDGER_DIR` (0700) when missing, then `chmod`s them explicitly (T-09), and checks with `os.lstat`: directory, not a symlink, owned by `trusted_uid`, exact mode. Normally the tmpfiles entry has created both at boot.
- Files: `<uuid>.json` and `manual-<page_kib>.json`, mode 0600, written via `.tmp-<name>-<pid>` (`O_CREAT|O_EXCL|O_NOFOLLOW`, `fchmod`), `fsync`, `rename`, directory `fsync`. No VM name is stored (SEC-23).
- Entry fields: `format`, `kind` (`vm` or `manual`), `uuid` (vm), `page_kib`, `needed`, `added`, `persistent_before`, `target`, `pool_at_release`, `state`, `created`, `updated` (both `CLOCK_BOOTTIME` seconds, SEC-29). States: vm `starting`, `allocating`, `running`, `releasing`; manual `allocating`, `allocated`, `releasing`.
- Loads use an `O_NOFOLLOW` open. A file with `format` > 1 is **foreign**: never counted, never deleted (SEC-20). An unreadable or invalid file is **corrupt**: logged, ignored in accounting, shown by `status`, never deleted automatically.
- `pending_need(size, exclude)`: Σ `needed` over `vm` ledgers in `starting` or `allocating`, same `page_kib`, other uuid, `boottime − created < STALE_STARTING_SECONDS`.
- `protected_pages(size, exclude)`: Σ `added` over every other valid ledger of that page size.
- `lock(timeout)` opens `LOCK_PATH` with `O_RDWR|O_CREAT|O_NOFOLLOW|O_CLOEXEC`, mode 0600, checks the owner with `fstat`, and loops `flock(LOCK_EX|LOCK_NB)` with `sleep(0.1)` until `monotonic()` passes the deadline (injectable, T-13). 0600 means no unprivileged user can hold it to block VM starts. Only `prepare_pages`, `mark_started`, `release_pages`, `alloc_manual`, `free_manual` and `release_stale` call it; `hugepages status`, check #11, `remove-hooks` and step 1 of `free --stale` load ledgers without it, and no code calls libvirt, prompts or writes output while holding it (the hook-lock rule of section 2, SEC-06).
- Two VMs starting together: libvirt may run two prepare hooks concurrently; the flock serializes them. While A is between prepare and started its ledger is `starting`, so B's shortfall includes A's need; an overestimate is returned at B's release.
- Restarts: a virtqemud restart gives `reconnect begin` (exit 0); ledgers survive in `/run`, so the later `release end` still frees the pages. A host reboot clears `/run` and the pools together.

### 7.6 `PoolIO` (the hook's only host access)

```python
class PoolIO:
    def __init__(self, root="/", trusted_uid=0): ...  # HookTripwire at once for root "/" while a TEST_ENV_VARS name is set
    # reader protocol, confined to root: every method goes through resolve() and an O_NOFOLLOW open (below)
    def exists(self, hostpath); def read_text(self, hostpath, default=None); def listdir(self, hostpath)
    def resolve(self, hostpath)                       # own readlink loop, never os.path.realpath (T-10)
    # pools:
    def meminfo(self); def page_sizes(self); def default_page_kib(self)
    def read_pool(self, page_kib) -> Pool
    def set_persistent(self, page_kib, count)         # write "%d\n" to .../nr_hugepages (O_WRONLY|O_NOFOLLOW, no O_CREAT)
    def compact(self) -> bool                         # "1" -> /proc/sys/vm/compact_memory, else node*/compact
    def hugetlbfs_mounted(self, page_kib) -> bool     # /proc/mounts, pagesize=
    def pci_function(self, bdf) -> dict               # exists, driver, boot_vga, has_drm, drm_nodes, pci_class
```

`resolve()` walks the path one component at a time with `os.readlink`, at most 40 links; an absolute target is re-rooted under `root` (for a fake root) and a target that leaves the root is refused. It is a copy of HostFS's confined resolver, and a differential test on random trees (relative, absolute, escaping and looping links) requires both to give the same answer (T-10).

Every other method is built on `resolve()` (T-10): it resolves its host path first and then opens the result with `O_NOFOLLOW|O_CLOEXEC`: files with `O_RDONLY`, the pool and compaction writes with `O_WRONLY` and never `O_CREAT`, directories with `O_RDONLY|O_DIRECTORY` and listed through the fd (`os.listdir(fd)`); `exists` is an `os.lstat` of the resolved path, and a `driver` or `iommu_group` link is read with `os.readlink` on the resolved parent joined with the link name. `read_text`, `listdir`, `meminfo`, `page_sizes`, `default_page_kib`, `read_pool`, `set_persistent`, `compact`, `hugetlbfs_mounted` and `pci_function` use only these primitives, so an absolute link in an intermediate component of a hand-built tree cannot reach the real `/sys`.

The hook writes only: `/sys/kernel/mm/hugepages/hugepages-*kB/nr_hugepages`, `/proc/sys/vm/compact_memory`, `/sys/devices/system/node/node*/compact`, and `/run/bluevm/**`.

### 7.7 Host inventory and the guard (SEC-04)

The guard is a safety net, not a security boundary: anyone who can define domains can remove the marker. It catches mistakes made through the GUI or virt-install. For a GPU that a host driver holds, libvirt refuses the start too, because the profile's GPU hostdevs use `managed='no'` (O-W17, section 8); `gpu-in-use-by-host` stays for its clearer message, which `check`'s `domain-guard` result always shows and a start shows only if the hook runs before libvirt's hostdev check (H-10; R4-tests-NF-03). It runs at prepare in the hook and in `check` (`domain-guard`). No GUI calls it in Phase 4: S10 only adds the Fix dialog (section 9.3), and the Phase 3 wizard gates every start with its own start gate (`evaluate_start_gate`, section 4.7 of the [wizard design](FASE3-WIZARD.md)), whose section 12 lists replacing its `start-disk` and `start-hostdev` checks with this function as later work; a GUI check before a hot-plug is later work too (R5-S-07). Hot-plug (`attach-device` on a running VM) is not seen by the hook; that gap is documented.

**Order of the guard and libvirt's detach** (R4-S-02). A refusal at prepare stops the start before QEMU runs [F: 4.3]. libvirt itself detaches a managed PCI device from its host driver before the guest gets it [F: 3.1]: a `hostdev` or `interface type='hostdev'` that says `managed='yes'`, or the controller of an `nvme` disk that libvirt manages (section 7.3 step 7). The facts here do not establish whether the prepare hook runs before that detach (section 8 item 3). For a managed PCI device that holds host storage or the host keyboard, or a GPU that a host driver holds, the guard therefore counts as protection against the detach only once H-10 shows that the hook runs first. Until then the protection that comes before any start is `check`'s `domain-guard` result and, in the wizard, its own start gate (R5-S-07). An unmanaged device is never detached by libvirt [F: 3.1]: libvirt refuses the start of an unmanaged PCI `hostdev` or `interface type='hostdev'` whose function a host driver holds (section 8), and for an unmanaged `nvme` source the facts here do not establish which step stops the start (section 4.2 check #7; R6-H-04). If H-10 shows that libvirt prepares the hostdevs first, P4-8, DV-4, section 10 point 12 and the section 18 row on host storage and input drop the claim for managed devices in a design revision after the hardware run.

`host_inventory(reader) -> HostInventory(storage_names, storage_disks, storage_devnums, storage_pci, esp_devnums, keyboards, input_pci, errors)`:
1. **Mounted block devices.** Every `/proc/self/mountinfo` line: a non-zero `major:minor` maps through `/sys/dev/block/<maj:min>`; a zero major with a `/dev/...` source (btrfs, some dm setups) maps through the resolved source; other filesystems are skipped. The mount point is the reason. `/boot/efi` and `/efi` also mark the ESP.
2. **Swap**: `/proc/swaps` partitions.
3. **btrfs members**: every link in `/sys/fs/btrfs/*/devices/` (each mounted btrfs filesystem lists all its devices there).
4. **Stacking**: for each name, `slaves/*` recursively (depth 8: dm-crypt, LVM, md); a partition adds its whole disk (`partition` file present: the parent sysfs directory); `dev` gives `major:minor`.
5. **PCI**: every component of the resolved `/sys/class/block/<disk>` path that matches `BDF_RE` goes to `storage_pci` with the reasons.
6. **Keyboards** (S-NF-02): every `/sys/class/input/input*` whose `capabilities/key` has bits 1–31 all set (the test udev's `input_id` uses for `ID_INPUT_KEYBOARD`), plus every USB interface with `bInterfaceClass` 03, subclass 01 and protocol 01 (boot keyboard). For each, the device path is resolved with `reader.resolve()` and walked upwards: the nearest USB device (a directory with `idVendor`) goes to `keyboards` with its vendor, product, bus and device numbers, and every BDF on the path goes to `input_pci`. This covers a USB keyboard and a classic Bluetooth HID keyboard, whose input device sits below the Bluetooth adapter. A keyboard input device with `id/bustype` 0005 (Bluetooth) on a virtual path (`/sys/devices/virtual/misc/uhid/...`, a BLE HID-over-GATT keyboard) marks every Bluetooth adapter as keyboard-bearing: each resolved `/sys/class/bluetooth/hci*/device` adds its nearest USB device to `keyboards` and the BDFs on its path to `input_pci`. Other virtual or platform keyboards (`uinput`, i8042) add nothing: no VM device can take them.
7. **Errors**: an unexpected read failure or an unmappable `/dev` source is added to `errors`; virtual devices without PCI parents (zram, loop) are not errors.

`classify_sources(domain, reader)` resolves each block source with `reader.resolve()` to a block device name, its `major:minor` (`/sys/class/block/<name>/dev`) and its whole disk; SCSI sources map through `/sys/bus/scsi/devices/<host>:<bus>:<target>:<unit>/block/*`. An unresolvable `/dev` path is marked unresolved.

`guard_domain(domain, inventory, functions, sources)` (pure) returns HookErrors:

| Code | Condition |
|---|---|
| `boot-vga` | a PCI hostdev has `boot_vga == 1` |
| `gpu-in-use-by-host` | a PCI hostdev has DRM nodes or a driver in `GPU_DRIVERS` |
| `host-storage` | a PCI hostdev, or the controller of an `nvme` disk, is in `storage_pci`; a block, storage or SCSI source is a host block device, a partition or the whole disk of a host disk (for example a Windows partition on the shared NVMe), or the ESP; a writable `filesystem` share of `/`, `/boot`, `/boot/efi` or `/efi` |
| `host-input` | a PCI hostdev is in `input_pci`; a USB hostdev matches a keyboard (vendor/product, or bus/device), a Bluetooth adapter that carries a keyboard included. Always refused until Phase 5 designs input passthrough (O-20); mice and game controllers without a keyboard interface pass |
| `guard-unverified` | a `/dev` source or SCSI source cannot be resolved; the inventory has errors and the domain passes through a mass-storage PCI function (class 0x01) or a block source; or `domain.unverified` is not empty (a disk or hostdev type `parse_domain` does not classify, S-NF-01) |

Regular files outside `/dev` (disk images) always pass. `disk type='volume'` sources are logged as unchecked (gap: the hook cannot ask libvirt). `check` resolves them through libvirt before it calls the guard (section 4.2 check #7; R6-H-03), and the wizard's start gate refuses every writable disk whose type is not `file`, a volume included (`start-disk`, section 4.7 of the [wizard design](FASE3-WIZARD.md); R6-T-08). Refusing whole-disk or partition passthrough of the host disk is the default; an explicit opt-in is owner decision O-19.

### 7.8 Messages (English only, one line, prefixed "blueVM hook: ")

`MESSAGES` holds `str.format` templates with named fields only (T-24) for: `bad-xml`, `unsupported-memory`, `page-size-unsupported`, `no-hugetlbfs-mount`, `host-too-small`, `low-memory`, `lock-timeout`, `alloc-failed`, `pool-write-failed`, `restore-incomplete`, `boot-vga`, `gpu-in-use-by-host`, `host-storage`, `host-input`, `guard-unverified`, `internal`. Examples:
- `gpu-in-use-by-host`: "PCI device {bdf} is driven by the host driver {driver} ({nodes}); a blueVM VM gets it only after it is bound to vfio-pci at boot. Run 'bluevm-host check' to see what this boot needs, for example 'bluevm-host setup-vfio' and a restart, or a restart into the default boot entry." The hook cannot read the records or the boot entries, so it names the check whose `gpu-binding` result gives the advice for this boot (section 4.2 check #5; R5-S-08).
- `host-storage`: "{source} holds host storage ({what}) and must stay with the host; use a disk image or a separate disk."
- `low-memory`: "starting VM '{name}' needs {need} of free memory for {pages} huge pages plus about {overhead} for QEMU; the host has {available} available and must keep {floor}. Close applications, choose the balanced profile, or reserve the pages right after boot with 'sudo bluevm-host hugepages alloc --profile default'."
- `alloc-failed`: "could not reserve {wanted} huge pages of {size} KiB for VM '{name}' (got {got} after compaction and one retry); the VM was not started. ..."

`hugepagecmd.HOOK_CODE_TEXT` has a translated `_()` text with `%(name)s` placeholders for each code; a test (S8) checks that both tables have the same keys and the same field names.

### 7.9 Proof that the hook never calls libvirt (T-18)

1. **Static test**: `ast` over `qemuhook.py`. Every `Import`/`ImportFrom`, nested or not, is in `{errno, fcntl, json, os, re, stat, sys, syslog, time, xml.etree.ElementTree}`. No call to `__import__`, `exec`, `eval`, `compile` or `importlib.*`; no attribute access on `subprocess` or `socket`; no string containing `libvirt-sock`, `virsh`, `/run/libvirt` or `/var/run/libvirt`. `sys.stdout`, `sys.__stdout__` and `os.write` appear only in `main()` (which saves the real stdout for the self-test and sets `sys.stdout = sys.stderr`) and `self_test()`; `print(` always has `file=` elsewhere.
2. **Runtime test**: a baseline module set from `[sys.executable, "-I", "-c", "pass"]`, then `[sys.executable, "-I", "-c", SCRIPT, hook_copy, fake_root, out_json]`, where `SCRIPT` loads the hook with `runpy.run_path`, builds `PoolIO(fake_root)`, a `Ledger` and a list logger (the default syslog logger raises under `VIRTINST_TEST_SUITE`, section 7.3 step 9), and drives prepare, started and release. Both children get `env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "VIRTINST_TEST_SUITE": "1"}`. The hook must add no module starting with `libvirt`, `virtinst`, `gi`, `subprocess` or `socket` beyond the baseline (sitecustomize, apport and coverage modules are in the baseline).
3. **Executable test**: `[sys.executable, "-I", "-B", "-X", "importtime", hook_copy, "vm", "reconnect", "begin", "-"]` with libvirt-formatted XML on stdin: exit 0, empty stdout, no forbidden module in the importtime lines.
4. **Stdout test** (with `capfd`): for every operation in `{prepare, start, started, stopped, release, migrate, restore, reconnect, attach}`, marked and unmarked XML, `run_hook()` writes nothing to fd 1.

### 7.10 SELinux

The hook gets `virt_hook_t` from the policy's file contexts through `restorecon` [F: 4.10]. On Fedora 45 there is no domain transition for qemu hooks, so the hook runs in `virtqemud_t`, which the policy declares permissive; its writes are logged as AVCs, not denied. An exec that stays in the caller's domain is also checked for `file:execute_no_trans`, and one that transitions needs `process:transition` and `file:entrypoint`, the caller's `read`, `open` and `getattr` on the hook, and `fd:use` and pipe access to the descriptors libvirt passes; the exec check of section 4.1 asks for the permissions of the case the policy computes (S-NF-06), and reports a transition into a separate domain as not verified, because the hook's other accesses in that domain cannot be queried (R1-SEC-NF-01).

Every file in `qemu.d` makes every VM operation execute it [F: 4.8]. If a future policy makes `virtqemud_t` enforcing without allowing it to execute `virt_hook_t`, every VM start fails while the hook is installed, and a failing `reconnect` kills running VMs. Therefore (SEC-05):
- `check` reports `selinux-hooks` (section 4.2) from the policy's access decision, and warns while the hook depends on the permissive domain.
- `install-hooks` refuses with `selinux-hook-denied` when the decision denies a required permission in an enforcing domain, and otherwise with `selinux-hook-unverified` whenever the exec would enter a domain other than `virtqemud_t`, also when its only denials come from permissive domains (section 4.1 step 4). When no decision can be read (`hook_exec_access` returns None), it refuses with `selinux-hook-unverified` while SELinux is enforcing or permissive, and gives no SELinux refusal while SELinux is disabled (S-R3-01).
- If execution is allowed but the pool writes are denied, `set_persistent` raises `EACCES`, prepare fails with `pool-write-failed`, and the message points to `ausearch -m avc -ts recent`.
- The `virt_hooks_unconfined` boolean is not used or shown: it only adds a transition for `virtnetworkd_t`. A minimal policy module is the remedy if ever needed (O-16). Permissive mode is never suggested.
- `/run/bluevm` and `/run/bluevm/hugepages` come from the tmpfiles entry at boot, so their label does not depend on which process created them; bluevm-host runs `restorecon` on `/run/bluevm` when it creates it itself.

---

## 8. GPU ownership before VFIO (D-01): analysis and decision

**Situation.** On the reference host nouveau binds the RTX 3070 Ti (10de:2482, 10de:228b) at boot, with GSP firmware on Ampere [F: 3.4]. With the `managed='yes'` that the profile writes before wizard slice W0, libvirt would unbind nouveau at every VM start and give the card back afterwards [F: 3.1]. GNOME's mutter, and on F45 possibly kmscon [F: 8.4], may hold `/dev/dri/cardN` or `renderDN` of that card. There are reports of exactly this runtime detach freezing GNOME or crashing the kernel on Ampere [F: 3.3]. On 21 December 2026 the owner approved O-W17 of the [wizard design](FASE3-WIZARD.md): its slice W0 changes `virtinst/bluevm/profile.py` so every GPU hostdev gets `managed='no'`; Phase 4 itself does not change `profile.py`. With `managed='no'` libvirt never detaches a function from its host driver at start and never reattaches it after stop [F: 3.1]. When a function is on neither vfio-pci nor another stub driver libvirt knows, libvirt refuses the start with "Unmanaged PCI device ... must be manually detached from the host" ([S] `virhostdev.c`; `[S]` marks a fact read in the libvirt source and not executed, as in the wizard design).

| Option | Mechanism | Host risk | Rollback | Verdict |
|---|---|---|---|---|
| A. Early binding with modprobe.d and dracut | `options vfio-pci ids=`, `softdep <drv> pre: vfio-pci`, `force_drivers+=" vfio-pci "`, initramfs rebuild | low: nouveau never binds and no DRM nodes appear; the display stays on the iGPU (precondition) | remove both files, restore or rebuild the images, restart | **default** |
| B. udev `mutter-device-ignore` on the NVIDIA DRM nodes | GNOME ignores the card, nouveau stays bound, libvirt swaps drivers at runtime | still high: render-node users, kmscon and GSP unbind bugs remain | remove the rule, trigger udev | Phase 6, with dynamic switching, which also needs `managed='yes'` again in a versioned profile change |
| C. A and B together | | B adds nothing while A is active | | no |
| D. `vfio-pci.ids=` on the kernel command line | needs vfio-pci before nouveau; both are modules, so it needs the softdep and the initramfs anyway [F: 3.2] | like A, plus boot entry changes | grubby inverse | no; A changes less |
| E. `driverctl set-override <bdf> vfio-pci` | per-BDF udev override, not in the initramfs, not installed by default | nouveau in the initramfs binds first, then a runtime override: the risky case | `driverctl unset-override` | only for identical-card hosts (O-12) |

**Decision.** Option A, implemented by `setup-vfio`. With `managed='no'` it is a precondition of every start of a blueVM VM, not only a way around the runtime detach. It is supported by:
1. The read-only `gpu-binding:<addr>` check (section 4.2).
2. The hook guard, which refuses to start a blueVM VM while the GPU still has a host GPU driver or DRM nodes (`gpu-in-use-by-host`, section 7.7). libvirt refuses such a start too (item 3); the guard stays because its message names the cause and the fix. With `managed='no'` libvirt never detaches the card at runtime, so the freeze path cannot be reached through a blueVM profile. A blueVM domain whose GPU hostdevs still say `managed='yes'` (defined before wizard slice W0, or edited by hand) is different. While early binding is active it starts, and libvirt, which finds the functions already on vfio-pci, unbinds nothing at start and gives nothing back at stop ([S] `virpci.c`, the reading v3 of this design relied on; checklist part F step 4 checks it; R4-tests-NF-01). Without early binding (an escape, rescue or fallback boot, or `remove-vfio` or a setup-vfio rollback and a restart) its start reaches libvirt's runtime detach unless the hook refuses it first, which depends on the order of item 3. The `domain-guard` check therefore warns about every such domain, whatever driver the card has, and advises `managed='no'` (section 4.2 check #7; R4-S-03).
3. vfio-pci before every start and after every stop: libvirt neither detaches nor reattaches the functions, so they stay on vfio-pci from boot until `remove-vfio` and a restart (`virpci.c`/`virhostdev.c`; hardware check H-10). A start while a function is not on vfio-pci is refused by libvirt and, with the hook installed and a host GPU driver or DRM nodes on the function, also by the guard of item 2. The facts here do not establish which of the two checks runs first, and so which refusal a start reports; H-10 records it on the reference host. The same order decides whether the guard can stop libvirt's own detach of any managed PCI device, such as a host NVMe or USB controller (section 7.7; R4-S-02). ARSITEKTUR's start flow (steps 4 and 7), its component row on libvirt and its "Konfigurasi VM target" sample are updated (DV-5). Phase 6, which may give the card back to a host driver while the VM is off, would revisit `managed` in a versioned profile change.

**Never touched:** the iGPU and its HDMI audio, every device outside the selected slot, every boot, storage and input device. `no-host-display`, `boot-vga`, `function-class` and `usb-input` enforce this before any change.

---
## 9. polkit, pkexec and the GUI

### 9.1 `data/bluevm/org.bluevm.host.policy.in` (S1)

The action id prefix `org.bluevm.host` is provisional (O-1). The file is English-only and not in POTFILES (DV-8, O-10).

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC
 "-//freedesktop//DTD polkit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/software/polkit/policyconfig-1.dtd">
<!-- blueVM: actions for running bluevm-host through pkexec. English only. -->
<policyconfig>
  <vendor>blueVM</vendor>
  <action id="org.bluevm.host.setup-vfio">
    <description>Bind a GPU to vfio-pci for virtual machines</description>
    <message>Authentication is required to change the boot configuration so a GPU can be passed to a virtual machine</message>
    <defaults>
      <allow_any>no</allow_any>
      <allow_inactive>no</allow_inactive>
      <allow_active>auth_admin</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">@BINDIR@/bluevm-host</annotate>
    <annotate key="org.freedesktop.policykit.exec.argv1">setup-vfio</annotate>
  </action>
  <!-- the same shape for: check, history, setup-iommu, remove-vfio, install-hooks,
       remove-hooks, hugepages, rollback -->
</policyconfig>
```

Rules, enforced by `tests/test_bluevm_policy.py` (S9):
- The DTD header is exactly the polkit one above (SEC-22).
- Action ids use only `[a-z0-9.-]`; the set of `exec.argv1` values equals the set of `hostcli.SUBCOMMANDS`.
- `allow_any` and `allow_inactive` are `no`; `allow_active` is `auth_admin` for every action, including `check` and `history` (no `_keep` reuse across pkexec calls, O-5).
- No `allow_gui`; `exec.path` is `@BINDIR@/bluevm-host`, which `configure_file` replaces with `bindir`.

From a source tree pkexec matches none of these actions and falls back to `org.freedesktop.policykit.exec` (auth_admin, generic prompt) [F: 6.5]. The GUI uses that only with the developer opt-in of section 9.2. Phase 4 ships no `.rules` file: a rule that grants access without authentication would weaken host protection.

### 9.2 `virtinst/bluevm/hostclient.py` (GTK-free, S9)

```python
PKEXEC = "/usr/bin/pkexec"
SUBCOMMAND_ARGS = {          # validators per subcommand; anything else is rejected
    "check": {"--setup-only": None}, "history": {"TXID": TXID_RE},
    "setup-iommu": {"--iommu-pt": None}, "setup-vfio": {"--gpu": BDF_RE},
    "remove-vfio": {}, "install-hooks": {}, "remove-hooks": {},
    "hugepages": {...},      # status | alloc --profile/--gib/--page-size | free [--stale]
    "rollback": {"TXID": TXID_RE, "--last": None, "--abandon": None},
}
GUI_ACTIONS = {"setup-vfio": False, ...}   # setup-vfio stays False until H-9 is verified (SEC-21)
class HelperUnavailable(Exception): ...
class HelperResult:   # __slots__ exit_code, data (parsed JSON or None), stderr, cancelled, not_authorized
def helper_path(privileged, srcdir=None, prefix=None, trusted_uid=0, environ=None, fs=None) -> (path, from_source)
def build_argv(subcommand, args, privileged, digest=None, helper=None) -> list
def preview(subcommand, args, spawn=None) -> HelperResult    # helper ... --dry-run --json (unprivileged)
def apply(subcommand, args, digest, spawn=None) -> HelperResult
    # [PKEXEC, "--disable-internal-agent", helper, subcommand, *args, "--yes", "--json", "--expect-plan", digest]
def read_history(hostfs) -> list      # /var/lib/bluevm/journal.json, unprivileged
```

- **Helper path** (SEC-17). Installed: `<prefix>/bin/bluevm-host`, which must be root-owned and not writable by group or others, else `HelperUnavailable`. From a source checkout the unprivileged preview may use `<srcdir>/bluevm-host`; a privileged run from the checkout needs `environ["BLUEVM_DEV_PKEXEC"] == "1"`, otherwise `HelperUnavailable` ("running from a source tree; set BLUEVM_DEV_PKEXEC=1 to run this checkout as root"). `srcdir` comes from `virtinst.__file__`, not from `BuildConfig` internals (T-24). A custom meson `--bindir` is a documented limitation.
- **Spawning.** Always an argv list, never a shell; `stdin=DEVNULL`; environment exactly `PATH=/usr/bin:/bin` plus the caller's `LANG`, `LANGUAGE` and `LC_*`; `--disable-internal-agent`, so pkexec never waits on the terminal the GUI came from. Previews have a 120 s timeout. Privileged runs have **no client timeout and are never killed** (a root process cannot be signalled by the user; SEC-18): the GUI waits in a worker thread, shows the operation as not cancellable, and treats a `PermissionError` from any signal attempt as "still running". The helper enforces its own deadlines (the bounded waits of section 2: Runner timeouts, lock timeouts, the non-blocking rpm lock, the inhibitor's D-Bus timeout and `LIBVIRT_DEADLINE_SECONDS` for every libvirt call) and restores on failure, so every privileged run ends (SEC-18).
- **Default spawn** is `subprocess.run`; while the tripwire is armed the default raises `HostAccessForbidden`, so tests must inject a spawn (T-03).
- **Exit codes.** 126: `cancelled` ("Authentication was cancelled."). 127: `not_authorized` ("Not authorized, or pkexec is missing."). Anything else is the helper's own code; its JSON is parsed, and a parse failure becomes a generic error. Exit 10 brings a new plan, which the GUI shows before asking again.
- Without privileges the GUI may call `check --setup-only --json`, `history --json`, `hugepages status --json` and any `--dry-run --json`. Through pkexec it may call only `SUBCOMMAND_ARGS` entries with validated arguments, always with `--yes --json --expect-plan`.

### 9.3 GUI (optional slice S10)

- `virtManager/bluevm/hostsetup.py` adds `vmmBlueVMHostSetup(vmmGObjectUI)` from `ui/bluevm-hostsetup.ui` (GTK 3.22): summary label, monospace TextView with the plan and notes, Apply and Cancel.
- In the Host Check tab, a result whose `action` is set and allowed by `hostclient.GUI_ACTIONS` gets a "Fix..." button; only for local connections, the same rule as `local_hostfs`.
- Fix runs `hostclient.preview()` in a thread and shows the dialog; Apply runs `hostclient.apply()` in a thread with Cancel disabled, shows the result and the restart note, and re-runs the checks.
- The page calls `hostcheck.summarize()` on its own results together with those of `check --setup-only --json` (section 4.4), so S10 adds `"note"` to the results of that JSON (section 3.7) and sets `CheckResult.note` from it; otherwise every note counts as a check that could not be completed (S2 review, V-04).
- Tests in `tests/test_bluevm_ui.py` with the existing `_FakeGObjectUI` stand-ins and a fake spawn.

---

## 10. Security model

1. **Least privilege.** Inspection, every `--dry-run`, `check`, `history` and `hugepages status` run without root. Only changing operations need root and refuse without it (exit 9). The GUI never runs as root; it uses pkexec per operation with `auth_admin`.
2. **Root-process hygiene** (SEC-02, SEC-14, S-NF-08). `#!<python3> -IB`; umask 022 before any import; fds 0–2 opened on `/dev/null` when closed; every catchable signal reset to `SIG_DFL` (then Python's `SIGINT`, `SIGPIPE` and `SIGXFSZ` handling restored) and the blocked mask cleared, so an inherited ignored `SIGCHLD` cannot turn child failures into exit status 0; soft rlimits raised to the hard limits (as root, which holds `CAP_SYS_RESOURCE` on the host: FSIZE, CPU, AS, DATA, NPROC unlimited and NOFILE ≥ 1024; without that capability the hard limits are kept, R2-tests-NF-A); environment reduced to `LANG`, `LANGUAGE`, `LC_*`, `TERM`, `PKEXEC_UID`, `SUDO_UID` with fixed `PATH` and `HOME=/root`; no bytecode written; `chdir("/")`; privileged logging only to `/var/log/bluevm-host.log` (0600). A root run from a checkout re-executes itself isolated and warns when the checkout is not root-owned.
3. **Every input the root process reads** (SEC-01 item 5):

| Input | Where | Validation |
|---|---|---|
| argv | `hostcli` | section 3.3: fixed choices, regexes, bounded ints, flags; `allow_abbrev=False`; no `@file` arguments |
| environment | prologue | the allowlist above; `PKEXEC_UID`/`SUDO_UID` digits only, recorded and never trusted |
| stdin | `confirm()` | read only for a y/N answer; never with `--json` |
| libvirt URI | `env.connect()` | constant `qemu:///system`; no option accepts a URI |
| sysfs/procfs values | `hostinspect`, `qemuhook` | IDs `^[0-9a-f]{4}$`; BDFs rebuilt from integers; modalias `^pci:[0-9A-Za-z*]+$`; kver `^[0-9A-Za-z._+~^-]{1,128}$` not starting with `-`; module names `^[a-z0-9_-]{1,64}$` |
| tool output | parsers | `grubby --info` by fixed line regexes; lsinitrd compared byte for byte; the rpm lock path validated (section 5.1) |
| records, journal, ledgers | `TxStore`, `Ledger` | section 5.6 validation, section 7.5 validation; `O_NOFOLLOW`; owner and mode checked |
| packaged hook bytes | `install-hooks` | header check; code-directory trust or `--from-source` |
| domain XML (hook) | from libvirtd only | 8 MiB cap, no DTD, namespace marker, UUID regex, BDFs from integers |

4. **No shell.** Every command is an argv list with `shell=False`, from `TOOLS` resolved to root-owned paths in `/usr/bin` or `/usr/sbin`, with a fixed environment, `cwd=/`, `close_fds` and its own session. The only other allowed argv is the installed hook's `--self-test`.
5. **Writes.** Only through `HostWriter`: component-wise allowlist with per-path operations; parents opened with `O_DIRECTORY|O_NOFOLLOW` and checked for owner and group/other write bits; temp files `O_CREAT|O_EXCL|O_NOFOLLOW` 0600 in the staging directory derived from the target; fsync, fchown, fchmod, rename, directory fsync, `restorecon`, label check, read-back. No executable temp file ever appears in `qemu.d`, on apply, undo or restore.
6. **Foreign files.** Never overwritten or removed without the blueVM marker (`# Managed by bluevm-host` or `# bluevm-hook-format:`). BLS entries, `/etc/kernel/cmdline` and `/etc/default/grub` are changed only by grubby; bluevm-host itself only removes a `/etc/kernel/cmdline` that grubby seeded during its own transaction.
7. **State files.** `/var/lib/bluevm/transactions` 0700, records and backups 0600 (they may copy root-only files); journal 0644 with a summary only; lock files 0600; `/run/bluevm/hugepages` 0700 and ledgers 0600 without VM names.
8. **pkexec and polkit.** `auth_admin` for every action, nothing from inactive or remote sessions, exit codes 126/127 never used by the helper, no client-side kill of a root process.
9. **Signals, crashes and orphans.** Signals become a cancel flag at safe points; restores always finish; children keep the setup lock; a crash leaves a write-ahead record that later commands refuse around and `rollback` (or `--abandon`) resolves, and the journal lists every record state, so `check` and `history` show it (section 5.6).
10. **Protections left on.** SELinux stays enforcing (no `setenforce`, `setsebool`, `chcon`, `semanage`); Secure Boot and lockdown are untouched and no out-of-tree module is loaded; `iommu=pt` is opt-in with a warning; no ACS override; nothing hides virtualization from the guest.
11. **The hook.** Runs as root under libvirtd with input from libvirtd only; stdlib-only, `-IB`; writes only the paths in 7.6; never calls libvirt (proved in 7.9); exits 0 on every path that is not its business, so it cannot break foreign VMs or `reconnect`. It is installed only when SELinux is disabled or the policy lets libvirt execute it in libvirt's own domain, `virtqemud_t` (a separate hook domain, or a decision that cannot be read, is refused as not verified).
12. **The guard is a safety net, not a security boundary** (section 7.7): a user who can define domains can remove the marker. It prevents accidents with host storage (an `nvme` disk included), the host keyboard (USB or Bluetooth), the boot display and host-driven GPUs, and refuses disk and hostdev types it cannot classify. For a managed PCI device, an `nvme` controller included, it acts before libvirt's own detach only if the hook runs first, which H-10 records; until then `check`'s domain guard and, in the wizard, its own start gate are the protection that comes before any start (R4-S-02, R5-S-07).
13. **Emergency exits.** `remove-hooks` and `remove-vfio` work from the file markers, without history and despite unrelated open or invalid records (an invalid record blocks only the exits that overlap the operation named in its txid, section 5.5); `rollback --abandon` closes a record that cannot be rolled back or cannot be read, and no other record can refuse it, so several open or invalid records never lock each other (S-R2-01); manual removal of every artifact is documented (section 11.6).
14. **Containers** (SEC-34). Changing commands refuse inside a container or toolbox, so a container's `/etc` and `/boot` are never reported as the host's.
15. **The libvirt group** is root-equivalent; `check` says so and never adds anyone to it (SEC-27).

---

## 11. Registration and packaging

### 11.1 `virtinst/bluevm/meson.build` (blueVM-owned)

The source list gains `bootargs.py`, `hooks.py`, `hostcli.py`, `hostclient.py`, `hostinspect.py`, `hostrun.py`, `hostwrite.py`, `hugepagecmd.py`, `qemuhook.py`, `setupcheck.py`, `txn.py`, `txncmd.py` and `vfio.py` (one coordinator line per slice), installed with the existing `install_data` to `pkgdir/virtinst/bluevm`. There is no `custom_target` here any more; `install-hooks` copies `qemuhook.py` from the installed package.

### 11.2 `data/bluevm/meson.build` (S1)

```meson
# blueVM: privileged entry point, polkit actions and runtime directories of bluevm-host.
# The policy is English only: xgettext has no polkit ITS rules in the build environment.

# The interpreter of bluevm-host, which may run as root: the system's /usr/bin/python3
# whenever the Python that meson found is that file. A PATH with /usr/sbin first (root's,
# and that of an RPM build in a container) finds /usr/sbin/python3, which no package
# provides, so the package could not be installed; a virtual environment links to it too.
bluevm_python = python3.full_path()
if import('fs').is_samepath(bluevm_python, '/usr/bin/python3')
  bluevm_python = '/usr/bin/python3'
endif

configure_file(
  input: 'bluevm-host.in',
  output: 'bluevm-host',
  configuration: {'PYTHON': bluevm_python, 'PKGDIR': pkgdir},
  install: true,
  install_dir: bindir,
  install_mode: 'rwxr-xr-x',
)

configure_file(
  input: 'org.bluevm.host.policy.in',
  output: 'org.bluevm.host.policy',
  configuration: {'BINDIR': bindir},
  install: true,
  install_dir: datadir / 'polkit-1' / 'actions',
)

install_data(
  'bluevm.tmpfiles.conf',
  rename: 'bluevm.conf',
  install_dir: prefix / 'lib' / 'tmpfiles.d',
)
```

`python3`, `pkgdir`, `bindir`, `datadir` and `prefix` are defined in the root `meson.build` before `subdir('data')`, so the root file is not edited. `bluevm.tmpfiles.conf`:
```
# blueVM: runtime directories of bluevm-host and its libvirt hook
d /run/bluevm 0755 root root -
d /run/bluevm/hugepages 0700 root root -
```

### 11.3 Upstream hook lines (S1)

- `data/meson.build`: `# blueVM: bluevm-host entry point, polkit policy and tmpfiles entry` and `subdir('bluevm')` after `subdir('icons')`.
- `virt-manager.spec.in`, `%files common`: the `# blueVM:` comment (no `%` inside it), `%{_bindir}/bluevm-host`, `%{_datadir}/polkit-1/actions/org.bluevm.host.policy`, `%{_prefix}/lib/tmpfiles.d/bluevm.conf`. All three land in S1 together with the files, so `rpmbuild -tb` in CI never sees an unpackaged file (T-08).
- `Requires:` (polkit, grubby, dracut, kmod, policycoreutils) and a `%preun` that only prints a warning are owner decision O-2. The tmpfiles directories appear at the next boot; until then bluevm-host and the hook create them (section 7.5).
- `virt-manager.spec.in`, header (added on 22 Dec 2026, P-4 in section 19.7): `Epoch: 1`, and `%global verrel %{epoch}:%{version}-%{release}`, so that the packages also require each other with the epoch. The package has the name of the distribution's `virt-manager`, which Fedora 45 has at 5.1.0-5. Without an epoch blueVM's 5.1.0-1 is the older one: dnf installs it over Fedora's as a downgrade, and the next `dnf upgrade` puts Fedora's back and removes `bluevm-host`, while an installed hook stays. Both were seen with dnf in a Fedora 45 container, and so was that the package with the epoch survives a full `dnf upgrade`. Three consequences:
  - The epoch never goes down again while the package keeps this name. A renamed package (rebranding, a later phase) needs none.
  - `dnf distro-sync` follows the repositories instead of the higher version, and by default a Fedora release upgrade works like it, so afterwards blueVM has to be installed again.
  - `sudo dnf distro-sync virt-manager virt-manager-common` is therefore also the way back to Fedora's packages (seen in the same container). What section 11.6 says about uninstalling applies to it too.
- Two builds of blueVM have the same number until the project's version changes. `dnf install <files>` of a second build says "Nothing to do" and keeps the first one; `dnf reinstall <files>` replaces it (also seen in a Fedora 45 container, 22 Dec 2026). Only the build time in the rpm database tells them apart.

Nothing else in the spec changes.

### 11.4 `po/POTFILES`

Inside the existing `# blueVM:` block, sorted, exactly the new modules that contain `_(` or `ngettext(`: `bootargs.py`, `hooks.py`, `hostcli.py`, `hostclient.py`, `hostinspect.py`, `hostrun.py`, `hostwrite.py`, `hugepagecmd.py`, `setupcheck.py`, `txn.py`, `txncmd.py`, `vfio.py`; with S10 also `ui/bluevm-hostsetup.ui` and `virtManager/bluevm/hostsetup.py`. `qemuhook.py` is never listed. `tests/test_dist.py::test_validate_pot_strings` must pass after each slice.

### 11.5 Lint

- black and ruff skip extensionless files in whole-tree runs; pre-commit passes shebang scripts explicitly. The gate (section 12.6) passes `./bluevm-host` and `data/bluevm/bluevm-host.in` explicitly. If ruff reports `INP001` for the template, it gets a file-level `# ruff: noqa: INP001`.
- pylint (meson test) covers `tests/`, `virtinst/` and `virtManager/`, so every new module including `qemuhook.py`. `protected-access` and `attribute-defined-outside-init` are enabled: the tripwire is public (`hostfs.tripwire_armed()`), and `Step.__init__` initializes `before` and `after` (T-24).
- codespell: meson's codespell test does not scan `data/bluevm/`; the GitHub codespell action scans the whole repo (T-26). A word codespell flags is changed in the blueVM text; `tests/data/codespell_dict.txt` (upstream) is not edited.
- `./bluevm-host` is committed with mode 100755. This checkout has `core.filemode=false`, so S1's handoff stages the mode once: `git add --chmod=+x bluevm-host` when the file is first added, or `git update-index --chmod=+x bluevm-host` later. The gate only reads the index: the `git ls-files -s bluevm-host` line must start with `100755`; otherwise the gate fails and prints that `git update-index` command. The gate never stages anything, so a partly staged change of the user stays as it is (T-09, T-NF-11, R1-tests-NF-E).

### 11.6 What stays after uninstalling (SEC-20)

Removing the RPM, or going back to the distribution's package (section 11.3), leaves the hook, both vfio files (the GPU stays on vfio-pci and future initramfs builds include it), kernel arguments and `/var/lib/bluevm`. docs/BLUEVM-HOST.md documents running `remove-hooks`, `remove-vfio` and `rollback` of setup-iommu **before** uninstalling (a remove command that refuses with `record-invalid` names the `rollback TXID --abandon` to run first, and no other record ever refuses that `--abandon`, section 5.5), and the manual removal of every artifact:
- hook: `sudo rm /etc/libvirt/hooks/qemu.d/bluevm && sudo systemctl try-reload-or-restart virtqemud.service`;
- vfio: `sudo rm /etc/modprobe.d/bluevm-vfio.conf /etc/dracut.conf.d/bluevm-vfio.conf && sudo dracut --regenerate-all --force`, then restart;
- kernel arguments: the inverse `grubby --update-kernel=ALL` command of section 6.1, which is printed after apply, stored in the record's `recovery.inverse`, shown by `history TXID`, and listed in docs/BLUEVM-HOST.md for every token combination the planner can produce, so it is available even after `/var/lib/bluevm` is gone;
- state: `sudo rm -r /var/lib/bluevm /run/bluevm`.
An outdated installed hook keeps running after an upgrade until `install-hooks`; `check` shows the installed and packaged format and sha256.

---
## 12. Testing

### 12.1 Isolation rules

- No test reads or writes the real `/sys`, `/proc`, `/dev`, `/lib/modules`, `/boot`, `/etc`, `/run`, `/var/lib` or `/var/log`; all host access goes through `make_env(tmp_path)`. Every production default that touches the host is tripwired (section 2.1).
- No test starts grubby, dracut, systemctl, restorecon, rpm, modprobe, pkexec or a shell. The only real subprocesses are `sys.executable` runs: the hook proofs, the prologue test, the `./bluevm-host --version` test and the `STEP_KINDS` import test.
- No skips, no `xfail`, no `importorskip`, no `unittest.skip`, in any `tests/test_bluevm_*.py` or `tests/bluevm_fakes.py` (a skip or failure disables upstream's `tests/test_checkprops.py`). No new VirtCLIParser options and no new XMLBuilder properties.
- Tests run as root in WSL and in the CI container, and root ignores file modes (T-02). So no test models "unprivileged" with `chmod 000` or `os.chown`. Unprivileged runs use `make_env(euid=1000)`, which installs the denying HostFS; ownership cases vary `trusted_uid` instead.
- Root is not equally capable everywhere: the CI job runs pytest as root in a `container: image: fedora:latest` job without options (`.github/workflows/ci.yml`), so it has Docker's default capability set, which lacks `CAP_SYS_RESOURCE` and cannot raise a hard rlimit; root in WSL can. A test whose outcome depends on a capability decides by a probe at run time, never by the environment's name, and asserts in every branch (the prologue test, section 12.3; R2-tests-NF-A).
- Modes never depend on the umask (T-09): key tests run under `os.umask(0o077)` and `os.umask(0o002)`, restored in `finally`.

**`bluevm_isolation`** (autouse fixture in `tests/bluevm_fakes.py`; every blueVM test module imports it with `from tests.bluevm_fakes import bluevm_isolation  # noqa: F401  # pylint: disable=unused-import`, so `tests/conftest.py` stays unchanged. Since 22 Dec 2026 `test_bluevm_registration_isolation_fixture` requires it of every `tests/test_bluevm_*.py`, the wizard's included):
- Process creation is wrapped in place (T-NF-01): `monkeypatch.setattr(subprocess.Popen, "_execute_child", guarded)` (one `# pylint: disable=protected-access` line), so every reference to `subprocess.Popen`, including one captured at import time, goes through the guard. Only `argv[0] == sys.executable` (or a rendered wrapper file under `tmp_path`, for the prologue test) may start; anything else fails the test (the guard records a violation, below, and raises an `AssertionError` that names the argv). The fixture also runs `monkeypatch.setattr(subprocess, "_USE_POSIX_SPAWN", False)` (R1-tests-NF-A): since Python 3.13 the original `_execute_child` spawns through `os.posix_spawn` whenever `close_fds=True` (the default) and no `cwd`, `pass_fds`, `start_new_session` or `umask` is given, wherever glibc has `posix_spawn_file_actions_addclosefrom_np` (2.34 and later, so WSL Ubuntu and Fedora 45), and that function raises here. With the knob off every allowed spawn takes the guarded fork-exec path. The attribute exists since Python 3.8, and `monkeypatch.setattr` fails loudly if a later Python drops it. `os.system`, `os.popen`, `os.exec*`, `os.spawn*`, `os.posix_spawn` and `os.posix_spawnp` raise.
- After each test it asserts that the cwd, the umask and the handlers of SIGINT, SIGTERM, SIGHUP, SIGQUIT, SIGTSTP, SIGTTIN and SIGTTOU are unchanged (T-04).
- Environment (added after the HERM-1 gate finding of 21 Dec 2026). `isolated(tmp_path)` sets `VIRTINST_TEST_SUITE=1` (the value `tests/__init__.py` sets) and `XDG_CACHE_HOME=bluevm_fakes.cache_home(tmp_path)` through the same `MonkeyPatch` as its other patches. Both return to their earlier state, set or absent, when the block ends, nested blocks included. Why: `tests/test_urls.py` removes `VIRTINST_TEST_SUITE` at import for the rest of the session. Without it, an unprivileged `hostcli.main()` (`make_env(euid=1000)`) reaches `cli.setupLogging()`, which creates `$XDG_CACHE_HOME/virt-manager/bluevm-host.log`, by default in the real `~/.cache`. `cache_home(tmp_path)` is `<tmp_path>-xdg-cache`, a sibling of `tmp_path` in pytest's base directory. It is unique per test (pytest's per-test directory names never contain `-`), outside `tmp_path` and so outside every fake root, `HostFS` root, `tree_snapshot()` and the spawn guard's tree, and not created up front. A test that removes `VIRTINST_TEST_SUITE` on purpose therefore logs there and nowhere else. `fake_root()` refuses a root above the `tmp_path` of the running test (22 Dec 2026), because it would hold other tests' files and this directory. A test's own `monkeypatch.setenv()` or `delenv()` of either variable still applies, because `monkeypatch` is set up after the autouse fixture and undone before it. `tests/test_bluevm_fakes.py` pins this in `test_bluevm_fakes_isolation_environment`, `..._environment_restored`, `..._suite_removed_before` and `..._cache_log`.
- **Violation list** (R2-tests-NF-C). A harness violation raises an exception that the code under test may catch: the engine turns any `Exception` during apply or verify into a restore and exit 6 (section 5.5), check providers turn one into a WARNING (section 4.2), and the hook turns one into exit 1 at prepare or a log line elsewhere (section 7.3). So the fixture owns a per-test list, `bluevm_fakes.violations()`, and every violation is appended to it before its exception is raised: the spawn guard (including `os.system`, `os.exec*`, `os.spawn*` and `os.posix_spawn*`), `FakeRunner` for a tool without a `SIMULATORS` handler, `make_env()` and the lazy `HostEnv` fields for a seam without an `ENV_SEAMS` factory, and every instance of a class in the registry `bluevm_fakes.VIOLATION_CLASSES`, which S1 creates with `RootOnlyRead` and `hostfs.HostAccessForbidden` and S6 appends `qemuhook.HookTripwire` to (the fixture wraps each class's `__init__` with `monkeypatch.setattr`, so the production modules stay unchanged and an instance is recorded wherever it is raised and whoever catches it). A hook copy loaded with `runpy.run_path()` (the S7 self-test handler of section 12.2 and step 6 of section 12.5) defines its own `HookTripwire`, so the loader passes the returned namespace to `bluevm_fakes.watch_hook_namespace(ns)`, which wraps that class the same way before any function of the copy runs; a `sys.executable` child records nothing in the parent, so its tests assert its exit status and output. The fixture's teardown fails the test when the list is not empty and prints each entry (kind, detail, the creating stack frame). A test that provokes a violation on purpose wraps it in `with bluevm_fakes.expect_violations(kind):`, which requires at least one violation of that kind inside the block and removes those entries; the tripwire matrix and the tripwire, guard, denying-HostFS, missing-simulator and missing-seam tests of section 12.3 use it.

**Denying HostFS** (T-02, T-NF-02). `HostFS(root, deny=ROOT_ONLY_PATHS)` models Fedora's permissions for an unprivileged user. Each entry has a kind:
- `dir` (a 0700 directory): `lstat`, `exists` and `isdir` of the directory itself work; listing it and every access below it are denied.
- `file` (a 0600 file in a readable directory): `lstat`, `exists` and `isdir` work; opening and reading are denied.
- `link` (a `/proc/<pid>/exe` link of another user's process): `lstat` works; `readlink`, `readlink_basename` and `exists`, which follow the link, are denied.

A denied strict call raises `PermissionError(EACCES)`, as on a real host; a denied lenient call raises `RootOnlyRead(AssertionError)`, which the isolation fixture records as a violation (above), because code must never read a root-only path leniently (that would turn "denied" into "missing"). Production never passes `deny`. `hostrun.ROOT_ONLY_PATHS` (S1, complete), as (pattern, kind):
`/boot/loader/entries` (dir), `/boot/efi` (dir: vfat mounted with `umask=0077` on a default Fedora install; confirmed in H-4), `/boot/initramfs-*.img` (file), `/etc/libvirt` (dir), `/var/lib/bluevm/transactions` (dir), `/run/bluevm/hugepages` (dir), `/run/bluevm/*.lock` (file), `/proc/*/fd` (dir), `/proc/*/exe` (link), `/proc/1/environ` (file).

Root-only reads that do not go through HostFS use the same deny set:
- `HostWriter.state()` and `read()`, `TxStore` record loads and the labeler's xattr reads call `env.hostfs.check_access(hostpath, op)` (`op` is `stat`, `list` or `read`) before the access. In production the deny set is empty, so the call costs nothing.
- `Ledger` takes an optional `deny` predicate, which `make_env(euid=1000)` sets. The hook never passes one.

An unprivileged test therefore fails loudly when code reads a root-only file instead of reporting "needs root" (T-02), also when the code under test catches the exception, because the teardown checks the violation list (R2-tests-NF-C).

**Tripwire matrix** (T-03, T-NF-07, T-NF-08). `bluevm_fakes.HOST_DEFAULTS` lists a factory per production default. S1: `HostFS("/")`; `RealRunner(env)` with the default `popen=None`, on a fake root and on an env stub with root `/`; a `HostEnv` with every `HOST_TOUCHING_FIELDS` field passed except one (for example `log_path`, `disk_free`, `process_setup`), which is left at its production default, one entry per field, `root` included (every other field passed, no `root`; R1-tests-NF-B); a `HostEnv` with every field passed and a `root` that resolves to `/`; `SystemNSS`; `SelinuxfsAccess` (the access and the create query); the rpm lock; the inhibitor; the default `connect`. S3 appends `HostWriter` and `TxStore`; S6 `PoolIO`, `Ledger` and the hook's default logger; S9 the `hostclient` default spawn. A parametrized test runs each factory twice, once with only `VIRTINST_TEST_SUITE` set and once with only `PYTEST_CURRENT_TEST`, and requires `HostAccessForbidden` from every factory except the hook's three, which raise `qemuhook.HookTripwire`, a `RuntimeError` (the hook cannot import `hostfs`); each run sits in `expect_violations` (above); a recording shim sees no host access before the exception (T-03). While a factory runs, the shim wraps `builtins.open`, `io.open`, `os.open`, `os.stat`, `os.lstat`, `os.statvfs`, `os.listdir`, `os.scandir`, `os.readlink`, `os.getxattr`, `os.chdir`, every `pwd.getpw*` and `grp.getgr*` function, `socket.socket`, `libvirt.open`, `libvirt.openReadOnly`, `libvirt.openAuth`, `virtinst.cli.getConnection` and `subprocess.Popen._execute_child`, and it records each `builtins.__import__` of `gi` or `gi.repository` (the inhibitor imports Gio lazily, so no D-Bus call can come before that import). This covers `SystemNSS` (`pwd`, `grp`), `SelinuxfsAccess` (`open()`), `HostFS` (`os.listdir`, `os.scandir`, `os.readlink`), the inhibitor (Gio) and the default `connect` (libvirt), so no factory can touch the host before it raises (R1-tests-NF-C).

### 12.2 Fakes (`tests/bluevm_fakes.py`)

Created in S1; afterwards coordinator-owned and append-only, one section per slice (T-08).

```python
FIXED_NOW = datetime.datetime(2026, 12, 21, 10, 15, tzinfo=datetime.timezone.utc)

class SysfsBuilder:                      # S1 (base), later slices append helpers
    """Builds a fake host tree. Every symlink target is relative; every file and directory gets an
    explicit chmod; kernels get distinct mtimes through os.utime. No age test ever sees a
    wall-clock mtime: every file whose age matters is stamped from explicit values or the fake
    clock (R2-tests-NF-B)."""
    def write(self, hostpath, text, mode=0o644); def mkdir(self, hostpath, mode=0o755)
    def symlink(self, hostpath, target)               # target made relative to the link's directory
    def cpu(self, vendor="AuthenticAMD", flags=("svm",)); def acpi_table(self, name)
    def iommu_group(self, number, bdfs, dtype="DMA-FQ")
    def pci(self, bdf, vendor, device, pci_class, driver=None, module=None, boot_vga=None,
            group=None, drm=(), modalias=None)
    def drm_connector(self, card, name, status, bdf)
    def usb_device(self, bdf, port, vendor, product, interfaces)   # interfaces: (class, subclass, protocol, key_bits)
    def input_device(self, parent_hostpath, key_bits, bustype=0x0003)   # S6: /sys/class/input/inputN below parent
    def bluetooth_adapter(self, hci, device_hostpath)  # S6: /sys/class/bluetooth/<hci>/device -> a USB interface or PCI function
    def block(self, name, bdf_path, partitions=(), slaves=(), devnum=None)
    def mountinfo(self, entries); def swaps(self, entries); def btrfs(self, fsid, members)
    def meminfo(self, total_kib, available_kib, hugepagesize_kib=2048)
    def hugepage_pool(self, page_kib, nr=0, free=0, resv=0, surplus=0, overcommit=0)
    def mounts(self, entries); def cmdline(self, text); def selinux(self, mode="enforcing")
    def secure_boot(self, enabled=True, lockdown="integrity"); def btime(self, epoch)
    def tool(self, name)                   # restorecon and modprobe: links to setfiles and kmod
    def kernel(self, kver, image=True, mtime=None, options=None); def rescue(self, image=True)
    def grub_defaults(self, **settings)    # S2: /etc/default/grub of Fedora with other settings
    def simulate_kernel_update(self, kver) # S2: what kernel-install does to the boot entries
    def leftover(self, kver, age_s, now)   # S5: /boot/initramfs-<kver>.img.tmp, 0600, mtime now - age_s
    def running_kernel(self, kver)         # S5: /proc/sys/kernel/osrelease, what uname -r prints
    def container_marker(self, name); def rpm_lock_file(self)
    def reference_host(self, fresh=True)
    def default_entry(self, kver)                      # S2: /.fake/grubby/default
    def simulate_reboot(self, now)                     # S5 appends the binding rules; now: env.clock()
```

`reference_host(fresh=True)` builds the machine of `tests/data/testdriver/bluevm-ref.xml` (T-20): Ryzen 5 5500GT (`AuthenticAMD`, `svm`); iGPU 1002:1638 (amdgpu, `boot_vga=1`, connected HDMI) and audio 1002:1637; RTX 3070 Ti 0000:01:00.0 10de:2482 and .1 10de:228b in one group with the dummy host bridge 1022:1632 and the GPP bridge 1022:1633; IVRS; meminfo with MemTotal 32 GiB and MemAvailable 28 GiB; a 2 MiB pool; `/dev/hugepages`; one NVMe holding `/` and `/home` (btrfs), `/boot` (ext4), `/boot/efi` (vfat) and a Windows partition; zram swap; a USB keyboard and mouse on a chipset USB controller; three kernels and a rescue entry; GRUB with BLS entries, set up like a clean Fedora 45 installation (entry files 0644 in the 0700 directory, `/etc/kernel/cmdline`, and `/etc/default/grub` with `GRUB_DEFAULT=saved`, `GRUB_ENABLE_BLSCFG=true` and `GRUB_CMDLINE_LINUX="rhgb quiet"`); SELinux enforcing; Secure Boot on. With `fresh=True` nouveau and snd_hda_intel are bound with `card1`/`renderD129`, and no blueVM file exists. With `fresh=False` the same host is built configured, without records: the golden vfio files, image manifests that hold the configuration (the rescue image excluded) and the slot on `vfio-pci` (appended by S5), and the packaged hook in `qemu.d` (appended by S7). Devices whose real IDs are unknown (NVMe controller, USB controllers, NIC) are marked as placeholders in both files.

The reference host is all-OK by construction (T-11, T-NF-10): both profiles keep at least 512 MiB more than `HOST_RECOMMENDED_KIB` and `MIN_AVAILABLE_AFTER_KIB` require (24 GiB + 512 MiB overhead leaves 7.5 GiB of MemTotal and 3.5 GiB of MemAvailable); `selinux_access` allows and `selinux_create` returns the source context (no transition), so the exec check passes; `/run/bluevm` (0755) and `/run/bluevm/hugepages` (0700) exist as the tmpfiles entry creates them; `/proc/cmdline` is written by the same function `simulate_reboot(now)` uses, and so is `/proc/sys/kernel/osrelease` once S5 has appended it; `btime` in `/proc/stat` is one hour before `FIXED_NOW`, so it lies before every time the fake clock hands out, and `simulate_reboot(now)` sets it to `now`, so a record applied before a simulated restart never has `applied_at` after `btime` and check #1 shows no "Restart to apply" WARNING (T-NF-10); and every fact `hostcheck.run_host_checks()` reads through the test driver and the fake root is OK.

`simulate_reboot(now)` (S5 appends the binding rules): derives the bindings from the fake config and the default kernel's image manifest (vfio-pci for the slot when both are present, else nouveau with DRM nodes), sets `/proc/cmdline` from the default BLS entry (the entry that `/.fake/grubby/default` names, or entry 0, which GRUB starts without a saved entry, when that file is missing) and `/proc/sys/kernel/osrelease` to its kernel (S5, for check #5's causes), clears `/run` (except `/.fake`) and then recreates `/run/bluevm` and `/run/bluevm/hugepages` as the tmpfiles entry does, resets the pools, sets `btime` to `now` (an aware datetime, truncated to whole seconds; an assertion refuses a `now` before the current `btime`) and advances the fake boottime. Callers pass `env.clock()`, which is later than every `applied_at`, `rolled_back_at` and `abandoned_at` that clock has handed out (T-NF-10).

`simulate_kernel_update(kver)` (S2) installs a kernel as kernel-install does on Fedora 45. The new entry takes its arguments from `/etc/kernel/cmdline`, or without that file from `/proc/cmdline` without `BOOT_IMAGE=` and `initrd=`, plus `$tuned_params`, and becomes the default entry. The older entries get `$tuned_params` and `$tuned_initrd` where these are missing; the rescue entry stays as it is.

`reference_host()` creates nothing under `/run` except those two directories, so a fakes self-test can require that `reference_host(fresh=True)` followed by `simulate_reboot(FIXED_NOW)` leaves `host_tree()` unchanged.

**As built in S1** (S1 fix round, 21 December 2026; later slices rely on these rules):
- `fake_root(root)` runs in `make_env()` and in `SysfsBuilder` before any `mkdir` or `chmod`. The root must be absolute, canonical (`os.path.realpath(root) == root`) and must not lead to `/`; pytest's `tmp_path` already is canonical.
- The spawn guard binds the real `_execute_child` signature (nested guards keep it through `functools.wraps`) and refuses `shell=True` whatever the argv. A file under `tmp_path` may start only when its first line is exactly `#!` plus `sys.executable`, optionally followed by a space and options such as the rendered wrapper's `-IB`.
- `SysfsBuilder.tool(name)` writes `FAKE_TOOL_SCRIPT` (`#!/nonexistent/bluevm-fake-tool`), so a fake tool can never start; tests that need a tool path use it instead of a `#!/bin/sh` script. `restorecon` and `modprobe` are links to `setfiles` and `kmod` in every fake host, as on Fedora (`TOOL_LINKS`).
- `HostAccessRecorder` (the tripwire matrix's shim) fails closed: it records the call, adds a `host-access` violation and raises `AssertionError`, and never calls the real function.
- `FakeClock.release()` never goes back: the clock moves on to `max(next, held + 1 s)`, so `recover()` starts after every value the crashed env handed out.
- `SysfsBuilder.write()` gives its owner the write bit back before rewriting a read-only fake file, so the S1 set also passes as a normal user (checked as uid 65534) and as root without `CAP_SYS_RESOURCE`.
- The static policy rules of section 9.1 already live in `tests/test_bluevm_registration.py` (`test_bluevm_registration_policy`), which checks that the `exec.argv1` values are a superset of `SUBCOMMANDS`. S9 adds the equality once S2 to S8 have registered their subcommands.

**Registries** (T-08, T-NF-06). The S1 base defines `SIMULATORS` (tool basename → factory `f(env) -> handler`), `ENV_SEAMS` (`HostEnv` field → factory `f(env) -> object`) and `HOST_DEFAULTS` (section 12.1). `make_env()` and `FakeRunner` read them at call time, so each later slice's section only appends entries: S1 `systemctl` and `rpm`; S2 `modprobe`, `grubby`, `virtqemud` and `libvirtd`; S3 `restorecon` and the seams `writer` and `labeler`; S5 `dracut` and `lsinitrd`; S6 the seams `pool_io` and `ledger`, and `qemuhook.HookTripwire` in `VIOLATION_CLASSES` (section 12.1); S7 the hook self-test handler under `bluevm`, the basename of `HOOK_PATH`. A tool without a handler fails the test with an `AssertionError` that names it; a seam without a factory raises the same way on first use. Both record a violation first, so the test fails even when the code under test catches the exception (section 12.1, R2-tests-NF-C).

**Simulators** (all in `bluevm_fakes.py`; each keeps its host state as files in the fake root, under `/.fake/` when it has no real path, so a frozen copy carries it):
- S1: `FakeRunner(env, handlers=None)` (overrides only `_execute`; `None` means the `SIMULATORS` handlers), `FakeSystemctl` (`is-enabled`, `is-active`, `show -p` and `try-reload-or-restart` with the output and exit status of the real tool for units that systemd can reload, like `virtqemud.service`, also for one that is not active or only starting, whose reload exits 0 without effect, and for an unknown one: `not-found` and 4, `inactive` and 4, and 5 for a reload; `script(failing_reloads=N)` lets the next N reloads exit 1 while the unit stays active, and `reloads` lists only those that worked), `FakeRpm` (`-q`, `-qf` with one or more owners of a file, `--eval %{_rpmlock_path}`), `FakeNSS`, `FakeSignals` (`raise_at(point, signum)`), `FakeInhibit`, `FakeRpmLock(busy=False)`, `FaultPlan`.
- S2: `rpm -qf --qf '%{NAME}\n'` (S2's entry replaces S1's `rpm` handler with a subclass that adds it), `FakeModprobe` (`-R <modalias>`; without a match exit 1 and modprobe's message), `FakeGrubby`, which answers like grubby 8.40-91 of Fedora 45: in all 483 recorded cases it gives the exit status, the output and the files of the real tool, and `test_bluevm_tooltranscripts.py` replays a sample of them. `--info=ALL`, `--default-index`, `--update-kernel=ALL|<kernel>` with `--args`/`--remove-args` following grubby-bls `update_args` (removing `key=value` drops only the first match; removing a bare key drops all; adding `key=value` drops all of that key, then appends) [F: 2.2]. The entries are sorted by file name like `sort -Vr` sorts them, so entry 0 need not be the newest kernel. ALL changes `GRUB_CMDLINE_LINUX`, but only when it has an argument, then the entries except those with `$kernelopts`, then `/etc/kernel/cmdline`, of which it keeps only the first line, or which it creates, when missing, from the last entry that `--info=ALL` lists, as `KernelArgsStep` records it in `seed` (section 6.1). `script(kernelopts=<value>)` gives `$kernelopts` a value in grubenv. Failure modes: "before any change", which exits 1, "after N entries" (`script(update_failures=[0, N, None])`, one item per coming update call; None lets it work) and "this file cannot be written" (`script(unwritable=[<pattern>])`). The last two go on with the other files, exit 0 and say it only on stderr, as the real tool does, so only what is read back afterwards shows them. For a normal user (`env.euid != 0`) `--info=ALL` prints nothing and `--default-index` an empty line, both with exit 0 and an error on stderr, and only a call that names a kernel exits 1 (T-NF-02, H-20). The default boot entry is kept in `/.fake/grubby/default`, which holds the kver of the entry's kernel or `rescue`, or what `saved_entry` can also hold: an entry id, an index or a title; without that file the default is entry 0. `--default-index` prints that entry's index, `SysfsBuilder.default_entry(kver)` (appended by S2; `"rescue"` names the rescue entry) writes the file, and no update call changes it except the scripted mode of S4's default-index test (`script(update_default=<kver>)`). For a stored default that names no entry (its kernel was removed) `--default-index` prints an empty line and exits 0. `--info=ALL` and `--default-index` can also be scripted to exit 1 for root (`script(fail=["info", "default-index"])`), for S5's `default-entry-unknown` tests (R6-T-04, R6-H-10, R6-H-02, R7-T-03). `FakeVirtqemud` answers `--version` with `<argv[0]> (libvirt) <version>` (default the test driver's version; scriptable, including "missing" and a version below 6.5.0) for `virtqemud` and `libvirtd` (T-NF-06).
- S3: `FakeRestorecon` (`-n -v` prints "Would relabel" for paths in a set; plain `restorecon` clears them), xattr dict for `SELinuxLabeler`.
- S5: `FakeDracut` and `FakeLsinitrd`: an image is a JSON manifest built from the fake `/etc/modprobe.d` and `/etc/dracut.conf.d`; dracut writes `<image>.tmp` then renames; failure modes "exit 1 before writing", "delete the image then exit 1", "leave <image>.tmp", timeout. Every file `FakeDracut` writes, the `<image>.tmp` it leaves included, gets its mtime from `env.clock()` through `os.utime`, never from the wall clock (R2-tests-NF-B). `SysfsBuilder.leftover(kver, age_s, now)` writes a root-owned regular `/boot/initramfs-<kver>.img.tmp` and stamps its mtime as `now − age_s`; tests pass `env.clock()` or the held time. Every `FakeLsinitrd` call exits 1 with a permission error when `env.euid != 0` (the images are 0600; T-NF-02). The binding rules that S5 appends to `simulate_reboot(now)` boot the entry that S2's `/.fake/grubby/default` names, entry 0 without it, so `/proc/cmdline`, `/proc/sys/kernel/osrelease` and the binding all follow the default entry, as FakeGrubby's `--default-index` reports it (R6-T-04, R6-H-10).
- S6: `SimKernel(PoolIO)`: pools with kernel semantics (reading `nr` returns persistent + surplus, writing sets persistent, lowering below in-use pages creates surplus), knobs `contiguous_pages`, `after_compact_pages`, `raise_on_set`, `in_use`, `meminfo`; records every write and compaction.
- S7: the hook self-test handler: `runpy.run_path()` on the installed bytes in the fake root, then `watch_hook_namespace()` on the result (section 12.1), then `self_test()` against `PoolIO(fake root)`, so a broken copy fails (T-01).

**Crash simulation that behaves like a crash** (T-05, T-NF-05). `FaultPlan.at(point, nth=1, path=None, crash=False)` fires at the `nth` occurrence of `point` whose target matches the `fnmatch` pattern `path`. HostWriter points (section 5.2) carry the target host path; the Runner points `runner:before` and `runner:after` (around every mutating call) match `path` against `" ".join(argv)`; undo points `undo:<step>:<phase>` carry the step's path or kernel. With `crash=True` it copies the fake root (and the store inside it) with `shutil.copytree(symlinks=True)` into `frozen/`, then raises `SimulatedCrash(BaseException)`. Whatever unwinding code does afterwards touches only the original tree. `recover(frozen)` builds a fresh `HostEnv` over the frozen copy; its `FakeClock`, fake boottime and fake monotonic clock continue from the values the crashed env would have returned next (the `FaultPlan` stores them with the copy, and a `hold` stays in force), so time never goes back across a simulated crash, and `copytree` keeps mtimes, so a leftover has the same age in the copy (R2-tests-NF-B). Without `crash` a fault raises `FaultInjected(Exception)`, which the engine handles like any other step failure; one plan may hold one such exception fault and one crash fault.

The crash matrix is generated, not hand-listed (T-NF-05): `crash_points(make, argv, fail=None)` runs the command once on a fresh root with `FaultPlan(record=True)` and returns every `(point, path, nth)` it passed, each with its window and with `env.active_step` and `env.phase` at that moment. The window comes from the files on disk at that moment, which are exactly what a frozen copy taken there holds, never from the in-memory record (`transition()` sets `state` before it writes `record.json`, section 5.6): `pre-txid` (the run's txid directory does not exist yet: `ensure_layout()`, the `restorecon` of the store directories, `reconcile()`), `none` (the txid directory exists, `record.json` does not), `open` (`record.json` holds an open state) or `closed` (it holds `applied`, `failed-restored` or `rolled-back`). Every matrix of section 12.3 covers three recorded runs: (a) the command; (b) the command with `fail="last"`, an exception fault at the last point that (a) passed with the last step active in phase `apply`, so the automatic restore runs and its points (state `restoring`, steps `undoing`, `after_undo_all`, `verify_undone`, the `failed-restored` write) are generated too, of which only those after the injected failure are added; (c) `rollback TXID` of the record that (a) applied. A parametrized test then crashes at each point on a fresh root prepared like its run, with the same exception fault, and checks in `recover(frozen)` (section 5.5):
- Runs (a) and (b), `pre-txid` and `none`. `pre-txid`: `host_tree()` equals the start; no txid directory and no journal entry of the run exist; `check` reports no open record, as root and unprivileged; the next apply exits 0 and completes the store layout, the `restorecon` of the store directories included (`ensure_layout()`, section 5.5). `none`: `host_tree()` equals the start; as root `check` reports no open record and lists the directory as `interrupted` (rule 2 of section 5.6); unprivileged it still shows the journal's `applying` entry with the lag note of section 4.2 #1, or nothing when the crash came before the journal write; the next apply exits 0, and its `reconcile()` removes the orphan txid directory and marks the journal entry `interrupted`, adding it when missing.
- Runs (a) and (b), `open`: `check` exits 5 with the `setup-transactions` ERROR (as root and unprivileged); `history --json` lists the txid with its open state; the next changing command exits 8; `rollback TXID` exits 0 and `host_tree()` equals the start; afterwards `check` and `history` show `rolled-back`.
- Runs (a) and (b), `closed`: as root `check` and `history` show the state on disk (`applied`, or `failed-restored` with `host_tree()` equal to the start); the next changing command's `reconcile()` brings a lagging journal entry up to date.
- Run (c), the rollback. Until the `rolling-back` write lands the record is still `applied` on disk (`closed`), and running the rollback again exits 0 with `host_tree()` equal to the start. In `open` (`rolling-back`) `check` exits 5 as root, and running the rollback again exits 0 with the start tree, without a `drift` refusal, because parts already undone are at their before stage (section 5.5 rollback step 4; for `KernelArgsStep` the stages of section 6.1, a seeded `/etc/kernel/cmdline` at its `seed` included). After the `rolled-back` write (the journal write and the deletion of the initramfs backups) `host_tree()` equals the start, root `check` and `history` show `rolled-back`, running the rollback again prints "Nothing to do" (exit 0), and the next changing command's `reconcile()` updates the journal and deletes the backups that the crash left (rule 1).

**Helpers.**
- `tree_snapshot(root, exclude=())`: host path → (ftype, mode, uid, gid, sha256 or link target) (T-26). `host_tree(root)` excludes `/var/lib/bluevm`, `/run/bluevm` and `/.fake` and replaces the `btime` line of `/proc/stat`, which `simulate_reboot(now)` sets, by a fixed line, for "the host is back where it started" (T-NF-10).
- `make_env(tmp_path, runner=None, euid=0, tty_answers=None, environ=None, **seams)`: the defaults of section 2.1, including the advancing `FakeClock` (`hold`, `advance`, `release`), the counter `rand_hex`, fixed `disk_free`, `environ={}`, `log_path=None` (passed explicitly, section 2.1), and `trusted_uid/gid = os.getuid()/os.getgid()` (so the `fchown` path runs). The code directory and the packaged hook are fresh copies inside the fake root at `/usr/share/virt-manager`, written byte by byte with explicit modes (directories 0755, files 0644), never with `shutil.copy2` or `copytree`, so the 0777 modes of a DrvFs checkout never reach them (T-NF-12).
- `run_cli(env, argv, expect_crash=False)` → `(exit_code, stdout, stderr)`: swaps `sys.stdout` and `sys.stderr` as well as the env streams (T-22) and restores `tests.setup_logging()` in `finally`. An escaping `KeyboardInterrupt` fails the test; so does a `SimulatedCrash`, unless `expect_crash=True`, in which case it returns `(CRASHED, stdout, stderr)` and fails when no crash happened (T-NF-05).
- `assert_read_only(env, argv)`: runs the command and asserts `tree_snapshot(root, exclude=())` is unchanged, no mutating Runner call, no PoolIO or Ledger write, and, with `--json`, exactly one JSON object on stdout.

### 12.3 Test files and cases

Every file also covers the negative paths of its module and uses `assert_read_only` for its `--dry-run` paths.

**`test_bluevm_fakes.py` (S1, plus one item each from S2 and S5)**
- `tree_snapshot` sees content, mode, owner and link changes; `reference_host()` has no absolute symlink, explicit modes everywhere, distinct kernel mtimes; its node devices equal those in `bluevm-ref.xml` (IDs, BDFs, IOMMU groups).
- A frozen copy holds the state at the fault point and not later writes, and `FaultPlan.at(point, nth, path)` fires at exactly that occurrence and no other, shown with the Runner points `runner:before` and `runner:after` of S1's base. The tests of `crash_points()` and its windows need the S3 engine and are in `test_bluevm_txn.py` (R3-tests-NF-C).
- FakeRunner goes through the shared template (unknown `argv[0]` and step-less mutating calls are refused); a tool without a `SIMULATORS` entry fails with an `AssertionError` naming it (T-NF-06). Under `bluevm_isolation` (R1-tests-NF-A): `subprocess._USE_POSIX_SPAWN` is False; `subprocess.run([sys.executable, "-c", "pass"], capture_output=True)`, with the default `close_fds=True`, exits 0; `subprocess.run(["/bin/true"])` fails the guard with its `AssertionError` and starts nothing; a direct `os.posix_spawn` call raises.
- Violation list (R2-tests-NF-C): the spawn guard, a tool without a `SIMULATORS` entry, a seam without an `ENV_SEAMS` factory, a `RootOnlyRead` and a `HostAccessForbidden`, each raised inside a bare `except Exception: pass`, are all recorded; the teardown check `bluevm_fakes.check_violations()`, called directly, fails on a non-empty list and passes on an empty one; `expect_violations(kind)` removes only the entries of its kind recorded inside its block and fails when that block recorded none. The violation tests that need the engine, the hook or a hook copy are in `test_bluevm_txn.py`, `test_bluevm_qemuhook.py` and `test_bluevm_hooks.py` (R3-tests-NF-C).
- Clock (R2-tests-NF-B): `FakeClock` adds 1 s per call, `advance(s)` adds `s`, `hold(t)` returns `t` until `release()`; `recover(frozen)` continues the crashed env's clock, boottime and monotonic values (its first clock value is later than every value the crashed env handed out, and a hold stays in force), and the frozen copy keeps mtimes. The fake-time tests of `FakeDracut` and the leftover sweep are in `test_bluevm_vfio.py` (R3-tests-NF-C).
- `reference_host(fresh=True)` followed by `simulate_reboot(FIXED_NOW)` leaves `host_tree()` unchanged; `reference_host()` writes `btime` one hour before `FIXED_NOW`, `simulate_reboot(now)` sets it to `now`, and a `now` before the current `btime` fails its assertion (T-NF-10); `reference_host(fresh=False)` creates no record under `/var/lib/bluevm`, and the configured state it adds is checked by the slices that add it (the vfio part in `test_bluevm_vfio.py`, the hook part in `test_bluevm_hooks.py`; R3-tests-NF-C); the code-directory and packaged-hook copies are not group- or world-writable, and `hostrun.code_trusted` accepts them with `trusted_uid = os.getuid()` and refuses them with another `trusted_uid` (T-NF-10, T-NF-12).
- `FakeSystemctl` answers for known, inactive and unknown units, and for a reload that fails while its unit stays active, as section 12.2 says; `restorecon` and `modprobe` are links in every fake host.
- For `euid=1000`, `FakeGrubby --info=ALL` and `--default-index` (appended by S2) exit 0 and show no entry, as the real tool does, and every `FakeLsinitrd` call (appended by S5) fails with a permission error (T-NF-02). These are the only items other slices add to this file, and S5 depends on S2, so the two additions never run in parallel (section 13; R4-tests-NF-06).

**`test_bluevm_hostrun.py` (S1)**
- `resolve_tool`: accepts a trusted tool; rejects wrong owner, group-writable, world-writable, missing, not in `TOOLS`, a symlink escaping the root, an untrusted parent. On the layout of Fedora (`restorecon` → `setfiles`, `modprobe` → `kmod`, `/usr/sbin` → `bin`) the answer is the trusted directory plus the tool's own name, and an untrusted directory anywhere on the way of the links is refused, the first and the last one included. `restorecon`, `modprobe` and one ordinary tool run through `Runner.run()` there with their own name as `argv[0]`; the name of the target is refused.
- Template: `argv[0]` outside `TOOLS` is refused (including `sh` and absolute paths); `TOOLS` contains none of `setenforce`, `setsebool`, `chcon`, `semanage`, `mokutil`, `grub2-mkconfig`, `driverctl`, `systemd-run`; the hook argv is allowed only exactly as `[HOOK_PATH, "--self-test"]`, non-mutating, with a trusted hook (wrong mode or owner refused); mutating without a step is refused; `restorecon` on a store directory is allowed, on another path outside a step refused.
- `RealRunner` on a fake root with a recording `popen`: argv list, `shell=False`, `env == FIXED_ENV`, `cwd="/"`, `start_new_session=True`, `pass_fds == env.inherit_fds`, stdin handling, 4 MiB cap, UTF-8 replacement; a timeout calls `killpg` with SIGTERM then SIGKILL and raises `CommandTimeout`, whose text says that the command did not finish in time (S2 review, N-02); `check=True` raises `CommandError` with the result; `check=False` returns it.
- `RealRunner(env)` with the default `popen=None` raises `HostAccessForbidden` in its constructor, on a fake root and on an env stub with root `/`, and the guarded `_execute_child` records no call (T-NF-01). A `RealRunner` whose injected `popen` starts `[sys.executable, "-c", "raise SystemExit(1)"]` with the keyword arguments it receives raises `CommandError` with returncode 1 (S-NF-08).
- `HostEnv` raises `HostAccessForbidden` for each `HOST_TOUCHING_FIELDS` field left at its production default, `root` included (every other field passed), and for an explicit `root` that resolves to `/` (T-NF-08, R1-tests-NF-B). `call_with_deadline` with a function that waits on a `threading.Event` and a 0.05 s deadline raises `LibvirtTimeout`, and the worker thread is a daemon (SEC-18). The tripwire matrix (12.1).
- `requested_by_uid` with `PKEXEC_UID`, `SUDO_UID` and junk; `printable()` escapes control characters.
- Production `SignalGuard` and `process_setup` with `signal.signal`/`getsignal` and `os.chdir` monkeypatched: the right handlers, restored on exit; cancel flag; `Cancelled` only from `check_cancel()`.
- Prologue: the text between the markers is identical in `data/bluevm/bluevm-host.in` and `./bluevm-host`. Runtime: the template rendered with `PYTHON=sys.executable` and a stub `PKGDIR` (a `virtinst/bluevm/hostcli.py` that dumps its process state as JSON), started from a `sys.executable` shim that closes fd 0, sets `SIGCHLD` to `SIG_IGN`, blocks `SIGTERM` with `pthread_sigmask`, lowers the limits of FSIZE, CPU, AS, DATA, NPROC and NOFILE and `execv`s it, with `umask=0`. The shim lowers each soft limit to a smaller value that still lets the stub start (for example FSIZE 64 MiB, CPU 600 s, AS and DATA 8 GiB, NPROC and NOFILE 512, or one less than the inherited soft limit when that is smaller). It lowers the hard limits too only when the test runs as root and a capability probe succeeds: a `sys.executable` child that lowers its hard FSIZE limit to 1 MiB and raises it back to the inherited value, which needs `CAP_SYS_RESOURCE` (root in WSL has it; root in the CI container and a normal user do not, section 12.1; R2-tests-NF-A). The test passes the probe's result to the shim and keeps the limits it inherited. The stub's dump shows: umask is 0o022, `dont_write_bytecode` and `isolated` are set, fd 0 is open on `/dev/null`, `SIGCHLD` is `SIG_DFL`, the blocked mask is empty, `SIGINT` is `default_int_handler` and `SIGPIPE` is ignored, a child the stub starts and that exits 1 reports returncode 1, every soft rlimit equals its hard one, and no `__pycache__` exists anywhere in the stub tree (SEC-14, S-NF-08). For the hard limits, as root with the capability FSIZE, CPU, AS, DATA and NPROC are `RLIM_INFINITY` and NOFILE is at least 1024 (the prologue raised what the shim lowered); without it (root in CI, or a normal user) each hard limit equals the inherited one. When the test runs as root (WSL, CI) it also asserts the scrubbed environment and `HOME=/root`; as a normal user it asserts the environment is kept. Every branch asserts; none is skipped.
- `[sys.executable, os.path.join(utils.TOPDIR, "bluevm-host"), "--version"]` with `XDG_CACHE_HOME=tmp_path` exits 0 and creates nothing in the checkout or in `tmp_path`.
- Privileged logging to a path under `tmp_path`: created 0600, a symlink at the path is refused, rotation at 4 MiB.

**`test_bluevm_hostcli.py` (S1)**
- Help lists every `SUBCOMMANDS` entry; `--version` returns before any `HostEnv` is built (a factory that raises proves it).
- Exit 2 for: a bad `--gpu`, TXID or digest; `--profile` with `--gib`; abbreviations (`--dry`, `--expect`); `@file` arguments; and `check --connect <uri>` for `qemu+ext:///system?command=/x`, `qemu:///system?socket=/tmp/s`, `test:///etc/passwd` and a virtinst magic URI, privileged and unprivileged, with spies proving `cli.getConnection` and `VirtinstConnection.open` are never called (SEC-01).
- `check` text and JSON on OK, warning and error fixtures exit 0, 4 and 5; `--setup-only` never calls `env.connect`; a raising `connect` gives the `libvirt` ERROR and the setup checks still run; a `LibvirtTimeout` of the connection or of the host checks gives the same ERROR with the advice to try again later, not the one to install libvirt.
- With a test-only operation patched into `SUBCOMMANDS`: no root → 9; `--dry-run` without root → 0; no TTY and no `--yes` → 3; TTY answers `n`, empty and EOF → 3, `y` applies; `--json` without `--yes` → 3 with one JSON object and no prompt; `--expect-plan` mismatch → 10 with the new plan; refusal → 8 with the tree unchanged; nothing to do → 0; a stdout that raises `BrokenPipeError` does not change the result.
- Data-driven over `SUBCOMMANDS`: with `--json`, stdout is exactly one JSON object and `obj["exit"]` equals the return code (T-22). A fake translation function that rewrites every string leaves codes, ids, states, paths and digests unchanged (T-19).
- No `EXIT_*` equals 126 or 127; logging is restored after `main()`.

**`test_bluevm_hostcheck.py` additions (S1)**: `advice_text` keeps the msgid and rendering; `parse_cpu_vendor` variants; the AMD advice has no `amd_iommu` and no kernel parameter; the Intel advice names `bluevm-host setup-iommu` and `intel_iommu=on`; the old assertions pass; `CheckResult.action` defaults to None and `CheckResult.note` to False, and a note changes neither the status nor the text of `summarize()` (S2 review, V-04).

**`test_bluevm_util.py` additions (S1)**: the HostFS confinement list includes `read_bytes`, `lstat`, `readlink`, `listdir_strict` and `resolve`; the call recorder also records `os.open`; `deny=` semantics per kind (T-NF-02): `dir` allows `lstat`, `exists` and `isdir` of the directory and denies listing it and every access below it, `file` allows `lstat`, `exists` and `isdir` and denies reading (R1-tests-NF-F), `link` allows `lstat` and denies `readlink`, `readlink_basename` and `exists`; strict → `PermissionError`, lenient → `RootOnlyRead`; `check_access(hostpath, op)` for `stat`, `list` and `read`; `resolve` with absolute, escaping and looping links; `walk` gives the same target and, in their order, all directories in which it looked a name up, those of the links on the way included; `HostFS("/")` under the tripwire raises `hostfs.HostAccessForbidden`, a `RuntimeError` subclass, which is the class `hostrun.HostAccessForbidden` names (T-NF-07).

**`test_bluevm_registration.py` (S1, data-driven so it is green after every slice; T-17)**
- `virtinst/bluevm/*.py` and the `virtinst/bluevm/meson.build` source list match in both directions.
- POTFILES in both directions: every blueVM module or `.ui` file with translatable text is listed, and every listed blueVM file exists and has translatable text; `qemuhook.py` is never listed and contains no `_(`.
- `ui/bluevm-*.ui` registration in `ui/meson.build` (moved here from the GTK-only UI tests).
- `data/meson.build` has the `# blueVM:` comment followed by `subdir('bluevm')`; `virt-manager.spec.in` has `%{_bindir}/bluevm-host` after a `# blueVM:` comment in `%files common`, and in its header one `Epoch:` tag after a `# blueVM:` comment, before the `verrel` that carries the epoch.
- The wrapper template has `#!@PYTHON@ -IB`, the prologue markers, `sys.path.insert(0, "@PKGDIR@")`, `from virtinst.bluevm import hostcli` and `hostcli.runcli()`; `./bluevm-host` has the re-exec block and the same prologue.
- Every `SUBCOMMANDS` and `CHECK_PROVIDERS` entry names an importable module and function.
- AST scans: no `pytest.skip`, `pytest.mark.skip`, `skipif`, `xfail`, `importorskip` or `unittest.skip` in `tests/test_bluevm_*.py` and `tests/bluevm_fakes.py`; no `virtinst/bluevm` module imports `virtManager`, `gi.repository.Gtk` or `gi.repository.Gdk`, and only `hostrun.py` imports `gi`; `ast.parse(feature_version=(3, 9))` succeeds for every new module and test file.

**`test_bluevm_hostinspect.py` (S2)**: CPU vendors; `iommu_state` with IVRS, DMAR, groups and domain types; `parse_cmdline` with quotes; `parse_grubby_info` with several entries, no `root=` line, two `root=` arguments and `$tuned_initrd`; `boot_snapshot` for ostree, sdubby (its package and `BOOT_ROOT=/boot/efi`), uki, kernelopts, no-bls (`GRUB_ENABLE_BLSCFG` with another value or in a file that a shell cannot read; not for a missing line or file), not-rpm (also with a second owner) and grubby-bls, unprivileged (denying HostFS) and as root, with and without a rescue entry; as root `boot_snapshot` reports the default entry that `SysfsBuilder.default_entry()` set (a kernel and the rescue entry), entry 0 without it, also when that is not the newest kernel, and `default_index` None with a reason when FakeGrubby's `--default-index` is scripted to fail (R6-T-04, R6-H-02); `default_error` in every case of section 4.1: None with a default index, "needs root" unprivileged, a failing and a timed-out `--info=ALL` (`entries` None) and `--default-index` with their error text, an output that is no index, an empty line for a stored default that names no entry, a `GRUB_DEFAULT` that is not `saved` or not set, an `/etc/default/grub` that cannot be read, and a grubby that is missing or was not run (R7-T-02, R7-T-03); `default_advice` where `/etc/default/grub` is the reason, with a known default entry once it is followed, and None in every other case; the note for `GRUB_SAVEDEFAULT=true`, with which the snapshot stays `complete`; `installed_kernels` order (mtime, then version), rescue excluded, missing image, and unprivileged with the denying HostFS it still returns `image_exists` and sizes; unprivileged `boot_snapshot` reports the UKI detection as "needs root", finds the rescue image through `lstat`, and never calls `FakeGrubby` or `FakeLsinitrd` (a handler that fails the test; T-NF-02); `kernel_present`; `pci_devices` → the RTX slot `IOMMU_READY` and the iGPU on the reference host; `function_state`; `drm_connectors`; `holders` (None unprivileged); `selinux_state` for `1`, `0` and no enforce file, and `"enforcing"` for an enforce file that cannot be read (a directory at that path) or holds other content (R5-S-09); `hook_exec_access` with scripted decisions (allowed, denied+permissive, denied, None) and the exec check of section 4.1 (S-NF-06): without a transition, only `execute_no_trans` denied → denied; with a scripted transition domain, `process:transition` or `entrypoint` denied → denied, and permissive when that domain is permissive; with a transition domain, only `Q`'s `file:open` denied → denied, only `fd:use` from `D` on `Q` denied → denied, only `fifo_file:read` denied → denied, and every permission allowed → `allowed` with `verified` false; with a transition domain, only `Q`'s `file:getattr` denied and `Q` permissive → `allowed` false, `permissive` true, `verified` false; without a transition `verified` is true (R1-SEC-NF-01); `map` denied or without an answer changes nothing but `unneeded`; the raw answer of Fedora 45 (`a0053 ffffffff 0 ffffffff 1 1`) gives `file:execute` and `file:execute_no_trans` denied, `permissive` true and `verified` true; `SelinuxfsAccess` parsing scripted `access` and `create` responses through an injected opener; `secure_boot_state`; `container_state` for each marker and for `/proc/1/environ` (root only), with its note when that file was not read (S2 review, N-03); `NAME+=value` in `/etc/default/grub` (S2 review, N-05); `package_managers` by comm, by exe basename (root) and with the 15-character comm `dnf5daemon-serv`, sorting kernel-install, dracut and grubby into `busy`, dnf, dnf5, dnf-3, rpm and yum into `commands` and packagekitd and dnf5daemon-serv into `daemons` (S-NF-07), without the processes of a container (a second number in the `NSpid` line), with those of a service that has a private mount namespace; `libvirt_group` through `FakeNSS`. Negative inputs (T-19): vendor/device ids that are not 4 hex digits, directory names under `/sys/bus/pci/devices` that are not BDFs, modaliases with characters outside `^pci:[0-9A-Za-z*]+$` and kernel versions starting with `-` are skipped and reported, never passed on.

**`test_bluevm_setupcheck.py` (S2)**: OK, WARNING, ERROR and INFO variants of each S2 check; unprivileged runs report "needs root" where documented and never hit `RootOnlyRead`; `container` ERROR; a scan of every advice and detail text of every registered provider on every fixture finds no "permissive", "setenforce", "setsebool", "virt_hooks_unconfined", "disable Secure Boot" or "amd_iommu=on" advice (in details, not in advice, the scan leaves out the fact sentences of checks #4 and #12, such as "SELinux is permissive."); check #3 is the same with and without a `default_error`; the libvirt-group text mentions administrator rights. Every INFO of these checks either says what is still open or is a note, and `check --setup-only` on the healthy host ends with "No problems found." for a user who is not in the libvirt group and with every SELinux mode (S2 review, V-04). Check #4 (S2 review, V-01 to V-03, V-05): the table `IOMMU_RULES` has a row for every combination of CPU, firmware table, groups, `/proc/cmdline`, `/etc/kernel/cmdline` and `GRUB_CMDLINE_LINUX` that gives another result; each row runs unprivileged and as root, on a host that bluevm-host can change and on an ostree host. An `/etc/default/grub` that cannot be read is read once, and once more only for the boot backend, because every read prints a warning. `ENTRY_RULES` has the cases that only the boot entries make different, with the line "boot entries: ..." for what no place shows. An empty or missing `GRUB_CMDLINE_LINUX` is no place: a host in each of its four forms goes through setup-iommu's change with `FakeGrubby`, a check before the restart, the restart and a check after it, and the detail names what a later grub2-mkconfig leaves out, but not what `GRUB_CMDLINE_LINUX_DEFAULT` has. A `GRUB_CMDLINE_LINUX` whose only argument has to go gets the command but not the action, and `FakeGrubby` shows that the inverse call does not bring it back. A loop over all mixes of such arguments shows that the action is there exactly when the plan of section 6.1 has changes, and another one that whoever follows the advice and restarts has an IOMMU after at most three rounds, with the `igfx_off` and the other arguments of before.

**`test_bluevm_hostwrite.py` (S3)**
- Create and replace give the content, mode and owner, under umask 077 and 002.
- Refused: symlinked parent, symlinked target, path outside the allowlist, an operation not allowed for the path (`write` to `/etc/kernel/cmdline`), `*` crossing `/` (`/boot/x/initramfs-1.img`, `/etc/modprobe.d/sub/bluevm-vfio.conf`), world-writable parent, group-writable parent, wrong-owner parent, `st_dev` mismatch through the seam.
- Step rule: a non-store write without a step raises `HostChangeOutsideStep`; store writes work without a step and never run `restorecon`.
- Each of the 11 fault points with an exception: no temp file left, original intact. With `crash=True`: the frozen copy may hold a temp file, and `FileStep.undo` there removes it.
- A `qemu.d` target stages in `/etc/libvirt/hooks`; at every fault point, for `atomic_write` and `atomic_copy_in`, `qemu.d` holds nothing but the final file (SEC-13).
- The real `SELinuxLabeler` over `FakeRestorecon` and an xattr dict: `restorecon` runs inside the step; a failing check raises; disabled without `/sys/fs/selinux/enforce`.
- Read-back mismatch raises; `remove` with a mismatching `expect` raises; `make_dir` sets exact modes; `remove_dir_if_empty`; `copy_out`/`atomic_copy_in` stream 3 MiB and keep the sha256; the tripwire fires for root `/`.

**`test_bluevm_txn.py` (S3)**
- Success: record `applied`, journal summary, digest; modes (journal 0644, records 0600, directories 0700).
- Failure at step i ∈ {0, 1, 2} in snapshot, apply or verify: exit 6, host tree as at the start, record `failed-restored`.
- Undo failure: exit 7, `restore-failed`, `manual_steps`; after clearing the fault, rollback gives `rolled-back` and the start tree.
- Frozen-copy crash matrix from `crash_points()` for a `FileStep`/`DirStep` operation, its failing run (`fail="last"`) and its rollback, each point checked against its window as in section 12.2: `pre-txid` → nothing of the run exists and the next apply exits 0; `none` → the next apply exits 0, the orphan txid directory is gone and the journal says `interrupted`; `open` → `check` exits 5 and `history --json` agrees with the record, the next apply exits 8, rollback restores the start tree; `closed` → root `check` and `history` show the state on disk and `reconcile()` updates the journal; every point of the rollback run → running the rollback again exits 0 with the start tree and no `drift` refusal, or "Nothing to do" once `rolled-back` is on disk (T-05, T-NF-03, T-NF-05). An open record of a two-file `FileStep` operation with one file already back at `before` and the other still at `after` gives no drift: the preview lists the first as "Already undone", and the rollback exits 0 with the start tree; a third state of either file is still `drift`. A crash after `make_dir` and before the `applied` save (at the `restorecon` `runner:before` of the `DirStep`, so no `created` is on disk) is rolled back with the new directory removed and `host_tree()` equal to the start; a directory that appeared between the snapshot and `make_dir` (`created: false`) is kept (T-NF-05).
- `crash_points()` itself (T-NF-05; moved here from `test_bluevm_fakes.py` because it needs the engine, R3-tests-NF-C): it lists every HostWriter, Runner and undo point of a recorded run with its window. The window is read from disk: a fault inside the `record.json` write of `transition(rolling-back)` is classed `closed`, because the file still says `applied`; points before the txid directory exists are `pre-txid`; with `fail="last"` the restore's points are listed, each `open` or `closed`, and none before the injected failure.
- Journal agreement (S-NF-03, T-NF-03): after exit 6, exit 7, a successful rollback, `rollback-failed` and `--abandon`, `check --json` (`setup-transactions`) and `history --json` agree with the record states, as root and unprivileged; after `--abandon` `check` no longer lists the txid. `reconcile()` rules 1–6, each on a constructed store; `open_record` writes the journal entry before `record.json` (a fault between them leaves an `interrupted` entry after the next command). After `reconcile()` has made one txid `interrupted` (rule 2, directory removed) and another `lost` (rule 4), root and unprivileged `history --json` and `check --json` list the same `interrupted` and `lost` txids; a journal-only `applied` entry whose directory is gone is shown as `lost` by `store.entries()` before any reconcile (R1-tests-NF-D).
- Invalid records (SEC-08, R1-SEC-NF-02): an unparseable `record.json`, a record that fails validation (a format-2 record included) and a directory with `backup/` but no record each block every changing command with exit 8 `record-invalid`, except `rollback TXID --abandon` and an emergency exit whose planned change ids match no pattern of the class that `OPERATION_CHANGE_IDS` gives the txid's operation: with test operations patched in as the two emergency exits and into `OPERATION_CHANGE_IDS`, the overlapping exit is refused, the non-overlapping one runs, and an invalid txid whose operation is unknown blocks both. `rollback TXID --abandon` keeps `record.json.invalid` (never overwritten) and writes the minimal record, which then validates; a crash between the copy and the write leaves `--abandon` repeatable; afterwards the commands run. `rollback TXID` of a txid without `record.json` prints "Nothing to do" and exits 0, also after `reconcile()` removed its directory (the journal's `interrupted` takes precedence, R1-tests-NF-D); of a `lost` txid it exits 8 `record-missing`.
- Derived steps under the step rule (T-NF-09): a failed apply and a rollback of a transaction with a scripted derived step that makes a mutating call in `after_undo_all` (as `InitramfsStep` and `ServiceReloadStep` do) succeed through the shared Runner template; with `env.active_step` cleared there, the same call raises `HostChangeOutsideStep`.
- Violation list (R2-tests-NF-C, R3-tests-NF-C): a test operation whose step calls a tool without a `SIMULATORS` entry exits 6 through the engine's restore, the list then holds one `simulator` entry naming the tool, and `check_violations()` fails with it, so such a test fails although the command exited 6.
- Package managers (S-NF-07): a busy `dracut` refuses before step 0 with exit 8 and the advice; a running `dnf` and an idle `packagekitd` do not refuse and add the note about updates; a busy rpm lock exits 8 with the advice to wait; a `dracut` that appears during an undo is logged and the restore finishes (exit 6, not 7).
- Retention: the older record is marked `pruned` before its backups are deleted; a crash between the two leaves a record whose rollback regenerates.
- Cancel: `FakeSignals` raises SIGTERM during step 1 → restore → exit 6 with the cancel message; a signal during restore → the restore finishes, then "Interrupted; the restore finished first".
- Open records block other changes (exit 8); a non-overlapping emergency exit runs, an overlapping one is refused.
- Several blocking records (S-R2-01), with test operations patched in as the two emergency exits and into `OPERATION_CHANGE_IDS`: two invalid records (format 2, as after a package downgrade), one for each exit's class, are abandoned one after the other, in both orders, each `--abandon` exiting 0 while the other record is still invalid, and afterwards both exits run; an open record left by a crash of one exit beside an invalid record of the other exit's operation: its `rollback` exits 0 and the other's `--abandon` exits 0, in both orders; two non-overlapping open records roll back in both orders, and either is abandoned while the other stays open; two open records that share a change id (a constructed store) refuse each other's `rollback` with `open-transaction` naming the other, and after the `--abandon` of one the other rolls back; an invalid record whose operation is unknown refuses an open record's `rollback` with `record-invalid` but not its `--abandon`; the `rollback` of an `applied` record exits 8 beside any open or invalid record; an invalid record of an overlapping class created between the preview and the lock (written by the `confirm` callback that `txn.rollback` calls before it locks) is found by rollback step 6 (exit 8 `record-invalid`, nothing changed). The record stores the plan's change ids as `change_ids`, and a record whose `change_ids` leave its operation's class fails validation.
- A different digest on re-plan exits 10 and changes nothing; a held lock exits 11 using the fake clock (no real waiting); the lock fd is in `env.inherit_fds` while held.
- A forced txid collision retries with a new suffix (T-14).
- Rollback: second rollback "Nothing to do"; `later-transaction` refusal, success after rolling back the later one; drift refusal, then `--abandon`, then the next change is allowed; preview, confirm, lock, then a record changed in between gives exit 10 (SEC-19).
- Validation: path outside the allowlist, bad backup name, kver starting with `-`, bad modalias, newer format, unknown step kind, a `fallback` that is not null, `"rescue"` or a kver, and a non-string `recovery` field are refused; `--abandon` accepts an invalid record.
- Final verification: a step whose result is changed after its own verify but before the final verify of apply step 7 fails the apply, and the tree is restored (T-19).
- `STEP_KINDS`: a `[sys.executable, "-c", ...]` child that imports only `virtinst.bluevm.txn` deserializes a record with every registered kind; every `Step` subclass under `virtinst.bluevm` is registered; an unknown kind is refused (T-07).
- `history` text and JSON, from `store.entries()` as root and from the journal unprivileged; `history TXID` unprivileged says "needs root"; `history` and `rollback --dry-run` pass `assert_read_only`.
- Restart pending (section 5.6; R5-S-01, R6-T-02), with a test operation whose plan has `reboot_required` and whose test step kind has `restart_required = True`: after its apply, check #1 gives "Restart to apply %(operation)s" and `history` REBOOT `pending`; after its rollback, which stores `reboot_required` true, check #1 gives "Restart to apply the rollback of %(txid)s (%(operation)s)" and REBOOT `pending` on the rolled-back entry; each as root and unprivileged, and neither after `simulate_reboot(env.clock())`. The rollback of a test operation with only `FileStep` and `DirStep` stores `reboot_required` false and gives neither. A `failed-restored` and an `abandoned` record of the same operation never give it.
- `txn.last_change()`, `txn.restart_pending()` and `txn.latest_change()` (R6-T-01, R6-H-01, R6-H-05), on constructed records and on the same entries as journal summaries, with equal results: two records rolled back in reverse creation order are ordered by `rolled_back_at`, so the older txid comes first; a tie goes to the later txid; an `abandoned` entry has its `abandoned_at` as last change, which `latest_change()` can return and `restart_pending()` never does; open, invalid, `failed-restored`, `interrupted` and `lost` entries have no last change.
- A record that is `rolled-back` on disk while its journal entry still says `rolling-back` (a crash between the two writes of `transition()`): `rollback TXID` prints "Nothing to do", exits 0 and leaves the journal entry `rolled-back`, so unprivileged `check` and `history` agree with root again; with `--dry-run` it changes nothing (R6-H-06).
- Rollback notes (R5-tests-F-03): a test step whose `undo_notes()` returns a note puts it into the text and JSON `notes` of `rollback --dry-run`, once also when two steps return it, and the notes leave the plan digest unchanged; a step that keeps the base `undo_notes()` adds none.

**`test_bluevm_bootargs.py` (S4)**
- Every planner row; a property loop over vendors, tables, groups and argument mixes never emits a token outside the sets and never `amd_iommu=on`.
- The planner and check #4 agree (S2 review, V-01): on every row of `IOMMU_RULES` in `tests/test_bluevm_setupcheck.py` the unprivileged plan has changes and no refusal exactly when the check has `action="setup-iommu"`, and on every other row its refusal, or "Nothing to do", is the one that section 4.2 names for the result of the check. On the `ENTRY_RULES` with a wrong default entry the root plan refuses `entries-differ` in place of "restart pending". The command that an argument refusal names is that of the check, and after it and a restart the host is in a row with an answer, also when only an entry holds the `igfx_off`.
- `--iommu-pt` (warning); `existing-value` for `iommu=soft`, `intel_iommu=sm_on` and mixed values; `igfx_off` → `intel_iommu=on,igfx_off`; `off` → `on`, and rollback restores `off`.
- `duplicate-args` and `entries-differ` from cmdline, file and (root) entries, and neither for a key that the plan does not touch; `entries-differ` from an entry (root): the unprivileged plan lacks it, the root plan adds it, the digests of the changes are equal, and the privileged apply exits 8.
- `entry-value` (root, SEC-10): an older entry or the rescue entry holds `intel_iommu=igfx_off` while `/proc/cmdline` and both files have no `intel_iommu=`, and an older entry holds `iommu=soft` with `--iommu-pt`: the root plan refuses with exit 8 and no grubby call is made.
- Backend refusals, including `kernelopts` as root.
- Intel apply: every entry updated except the rescue entry; `/etc/kernel/cmdline` seeded and updated; `GRUB_CMDLINE_LINUX` updated; default index unchanged (a FakeGrubby that changes it makes verify fail and the step undo, T-19); `reboot_required`; the recovery text names the rescue title and the actual tokens; without a rescue entry it says no entry keeps the old parameters; its step 4 and `recovery.inverse` hold the exact inverse ALL call (for an `igfx_off` replacement: `--remove-args="intel_iommu=on,igfx_off" --args="intel_iommu=igfx_off"`), which is printed after apply and by `history TXID`, and running that argv through `FakeGrubby` restores every entry's multiset (SEC-20).
- Rollback: multisets restored, seeded `/etc/kernel/cmdline` removed, an edited seed left with a note, an entry added after apply loses the token; the record stores `reboot_required` true through `KernelArgsStep.restart_required`, so check #1 gives "Restart to apply the rollback of %(txid)s (setup-iommu)" until `simulate_reboot(env.clock())` (R6-T-02); two kernels installed and the two oldest removed after apply → rollback exits 0 and lists them as gone, in the JSON preview with the action `ensure` and the params `{"undo": "gone"}` (SEC-09, R5-tests-F-07). The preview of an ordinary rollback (`rollback --dry-run`, text and JSON) lists the seeded file as "Remove /etc/kernel/cmdline (created by grubby during the change)" on the default Intel add and on both replacements, and the edited seed as "Keep /etc/kernel/cmdline (changed since grubby created it)" (R3-tests-NF-B). The edit adds a token of a key the change does not touch (for example `loglevel=3`), so the inverse leaves it and the file differs from `seed`. On the `off` → `on` fixture, an edit that changes `intel_iommu=on` back to `intel_iommu=off`, the value `seed` holds, puts the file at its before stage, so it is listed as "Remove" and removed; an edit to any other value, for example `intel_iommu=on,sm_on`, puts it at neither stage, so `rollback` refuses with `drift` (exit 8) and the file stays (section 6.1 drift; R5-tests-F-09, R6-T-03). In the JSON the Remove line has the action `remove` and the Keep line the action `ensure` with the params `{"undo": "keep"}`, and the two previews have different plan digests (R4-S-10).
- grubby failing after 1 of 3 entries → exit 6, restored; the generated frozen-copy crash matrix (section 12.2, its three runs) over the grubby calls (`runner:before`/`runner:after`, by `nth`), the restorecon calls and the undo points, each checked against its window; a rollback that crashed after its inverse ALL call (every entry back at `before`) runs again with no `drift` refusal and no second grubby call (T-NF-05). The matrix runs on three fixtures: the default Intel add, where grubby seeds `/etc/kernel/cmdline`, the `off` → `on` replacement and the `igfx_off` replacement, both also with a seeded file (T-NF-05). In both replacement fixtures the replaced `intel_iommu=` token is the last argument of every BLS entry, the rescue entry included, and of `GRUB_CMDLINE_LINUX`, and the fixture asserts it: grubby appends a token it adds again at the end of the line [F: 2.2], so only then is the rolled-back `host_tree()` byte-equal to the start, as the windows of section 12.2 require (R3-tests-NF-A). None of the three fixtures holds `iommu=off`, so the inverse call re-adds no removed token (DV-18; R4-S-09, R4-tests-NF-05). On each, a crash after the inverse ALL call and before the seed removal (at its `runner:after` and at every HostWriter point of the `remove`) is finished by running the rollback again: while the seeded file still exists, the preview of that rollback lists it as "Remove /etc/kernel/cmdline (created by grubby during the change)", never as "Already undone" (R3-tests-NF-B), and the rollback gives exit 0, no `drift` refusal, no second grubby call, the seeded file removed and `host_tree()` equal to the start; a crash after the apply's ALL call and before the `applied` save (no `after` in the record) rolls back to the start tree, the seeded file removed, because `seed` was saved with the `snapshotted` status; a seeded file whose tokens differ from `seed` (FakeGrubby scripted to seed from another entry) is kept with a note and never removed.
- Argument order (DV-18, R3-tests-NF-A): one more `off` → `on` fixture, with a seeded `/etc/kernel/cmdline`, has `intel_iommu=off` in the middle of every BLS `options` line, the rescue entry included, and of `GRUB_CMDLINE_LINUX`. After apply and rollback (exit 0) the token stands at the end of those lines, so `host_tree()` differs from the start exactly in the BLS entries and `/etc/default/grub`. The rollback is checked with `args_tree(root)`, a helper of this test file built on `host_tree()` output: it replaces the sha256 of each BLS entry and of `/etc/default/grub` by the sha256 of the file with its `options` line, or its `GRUB_CMDLINE_LINUX` value, rewritten as the sorted list of its tokens, and keeps every other line and path byte for byte; `args_tree()` after the rollback equals `args_tree()` at the start. `host_tree()` itself (S1's base in `tests/bluevm_fakes.py`) does not change.
- Second apply "Nothing to do"; pending restart note; `package-manager` refusal, rpm lock busy, a `dracut` appearing before the rescue call → restore.
- Unprivileged (denying HostFS) and root digests are equal; when they are made to differ, the GUI path gets exit 10 and the new plan.
- On a fake root with `/sys/fs/selinux/enforce`, every `restorecon` call happens inside a step (T-01).

**`test_bluevm_vfio.py` (S5)**
- Golden files through `utils.diff_compare` (T-26); sorted ids; softdeps from `FakeModprobe` plus the bound drivers, vfio excluded; only the RTX slot ids; the iGPU never appears.
- Each refusal code, including `usb-input` through an inventory keyboard below a USB function of the slot, `disk-space` at exact boundaries (one byte below and at the threshold, SEC-16), and `bad-tool-output` for a `modprobe -R` line that is not a module name (T-19).
- Fallback: with a rescue entry all kernels are rebuilt; without one and with two kernels the one that is not running is untouched and the plan says so; one kernel without rescue gives the warning. Without a rescue entry and with three kernels (R5-S-04): with `running_kernel()` naming the newest, the oldest is the fallback; naming the oldest, the middle one is; a re-run from another boot keeps the recorded fallback (as root "Nothing to do"); a re-run from a boot of the recorded fallback kernel rebuilds it and names the oldest other kernel, which as root, because its image already holds the configuration, gives `fallback` null and the warning. As root, with `SysfsBuilder.default_entry()` naming the kernel the plan keeps, or `"rescue"` on a host with a rescue entry, setup-vfio exits 8 with `fallback-default` and its advice and changes nothing, while the unprivileged plan has the same digest and no such refusal (section 5.3). With FakeGrubby's `--default-index` scripted to fail for root, setup-vfio exits 8 with `default-entry-unknown` and changes nothing, on a host with a rescue entry and on one without, and the unprivileged plan again has the same digest and no such refusal (R6-H-02, R6-T-06). With `GRUB_DEFAULT=0` it refuses in the same way, and the advice is `default_advice`, not the grubby calls (section 19.8, V-01). The record and the journal store `fallback` (`"rescue"`, the kver, or null when the chosen kernel's image already holds the configuration); `gpu-binding` then reports INFO for the fallback, no WARNING for its image, and the WARNING "No boot entry without early binding remains" after the fallback kernel is removed or when `fallback` is null (S-NF-05).
- Apply writes the files, rebuilds and verifies the images, stores backups and per-kernel status; configured kernels are skipped; a cancel between kernels restores and exits 6.
- dracut failing on kernel 2 before writing → exit 6, kernel 1 restored byte for byte, files removed; dracut deleting the image then failing → backup restored; a leftover `<image>.tmp` of another build (`SysfsBuilder.leftover`, ages from the fake clock held at a fixed time, section 12.2) is removed only when root-owned, regular, newer than the record and older than 60 s, and a younger one is left and named in the result with the `pgrep -x dracut || sudo rm -f` command (R2-tests-NF-B). The temp file of the step's own `dracut` call is removed whatever its age (S-R2-02): `FakeDracut` "leave <image>.tmp" on kernel 2 → exit 6, no `.tmp` left, `host_tree()` equal to the start; the same mode with a crash at that call's `runner:after` (per-kernel status `applying` on disk), then `rollback` of the recovered record → exit 0, no `.tmp`, the start tree; and with an administrator's `dracut` scripted busy for the first 30 fake seconds of the undo, the file is removed only after it ended. `vfio.leftover_stale` at exactly 59, 60 and 61 s before `now` (explicit values) gives false, false and true. An in-flight `FakeDracut` of an administrator's build (a fake `/proc/<pid>/comm` `dracut` and its `<image>.tmp`) during a restore and during a rollback: with the fake clock the undo waits 300 s, then leaves that temp file and that image byte for byte, runs no dracut for the kernel and exits 7 with the manual steps; when the fake process is scripted to end after 30 fake seconds, the undo then proceeds and exits 6 (restore) or 0 (rollback) (R1-SEC-NF-03).
- Leftover sweep (SEC-03): a root-owned regular `/boot/initramfs-<kver>.img.tmp` older than 60 s, left by a crash and kept by `--abandon` (the test advances the recovered env's clock by 120 s after the `--abandon`, so the age comes from the fake clock; R2-tests-NF-B), is listed in the plan notes, counted as free space by `disk-space`, removed at the start of the next setup-vfio and of the next remove-vfio before the first dracut, and recorded in `leftovers`; a younger one, a symlink, a non-root-owned file and any file while a busy `dracut` process exists are left alone; with a satisfied plan ("Nothing to do") the leftover stays and the note carries the manual command; the `--abandon` manual steps contain the `pgrep -x dracut || sudo rm -f` line. Fake time (R2-tests-NF-B; moved here from `test_bluevm_fakes.py`, R3-tests-NF-C): the `<image>.tmp` that `FakeDracut` leaves has the fake clock's time as its mtime; with the clock held at T, a `SysfsBuilder.leftover` stamped 61 s before T is removed by the sweep of setup-vfio and one stamped 59 s before T is kept, with the same results for T = `FIXED_NOW` and T = `FIXED_NOW` plus ten years, so neither depends on the wall clock.
- A restore fault → exit 7 with the exact `cp` command; the generated frozen-copy crash matrix (section 12.2, its three runs) over every HostWriter point (backups included), every dracut call (by `nth`, so kernel 2 is reached) and every undo point, each checked against its window; the crash window (status `applying`, no `after`) restores the backup (SEC-12).
- Kernels installed after the change (S-NF-04): apply, install a newer kernel (its image built with the configuration), rollback → the new kernel is `added-after`, listed by the preview as "Rebuild ... (installed after the change)", rebuilt without the configuration, and `verify_undone` checks every installed image except the rescue image; the symmetric remove-vfio case (a kernel installed after remove-vfio) is rebuilt with the configuration by the rollback of remove-vfio. Also: after an image was rebuilt by someone else (regenerated); apply, install two kernels, remove the two oldest, rollback → exit 0, its preview listing the removed kernels as "Skip ..." with the action `ensure` and the params `{"undo": "gone"}` in the JSON (SEC-09, R5-tests-F-07).
- Retention: after a second applied vfio transaction the older record's image backups are pruned, and its rollback preview says "Rebuild (backup pruned)".
- Lost backup → `rollback-failed` → `rollback --abandon` → `remove-vfio` works (SEC-08).
- `remove-vfio` without history; foreign file refused; "Nothing to do" as root (`plan.satisfied`); runs while an unrelated `setup-iommu` record is open; refused while a `setup-vfio` record is open; runs beside an invalid `setup-iommu` or `install-hooks` record and is refused with `record-invalid` beside an invalid `setup-vfio` record (R1-SEC-NF-02); an open remove-vfio record left by a crash beside an invalid `setup-iommu` record: the `rollback` of the first and the `--abandon` of the second exit 0 in both orders, and invalid `setup-vfio` and `install-hooks` records (format 2) are abandoned in turn, after which remove-vfio runs (S-R2-01); the generated frozen-copy crash matrix of remove-vfio and of its rollback (T-05, T-NF-05).
- `gpu-binding` check variants, including `boot_vga` with configuration present and the SSH/motherboard advice. For a slot function on `nouveau` and for one bound to no driver (O-W17), each as root and unprivileged unless a case names one: without configuration, the ERROR with `action="setup-vfio"`; after setup-vfio and before a restart, the WARNING "Restart to apply", as root from the record and unprivileged from its journal entry, and with `/var/lib/bluevm` removed the ERROR "Early binding did not take effect" whose detail says that no record shows when the configuration was written (R5-tests-F-06); after `simulate_reboot(env.clock())` with the function set back through `SysfsBuilder.pci()`, the ERROR "Early binding did not take effect" and never "Restart to apply", with the cause and advice of section 4.2 check #5 for each state: `module_blacklist=vfio_pci` on `/proc/cmdline`; `BOOT_IMAGE=(hd0,gpt2)/vmlinuz-0-rescue-<machine-id>`, with the GRUB device prefix, so only a match on the file name finds it (R5-S-10; both written with `SysfsBuilder.cmdline()`); `running_kernel()` naming the recorded fallback kernel, unprivileged from its journal entry; as root a running kernel whose image lacks the configuration (`action="setup-vfio"`), which unprivileged gives the H-8 diagnostics with the line that names `sudo bluevm-host check` (R5-tests-F-06); and none of these (the H-8 diagnostics) (R4-S-01, R4-tests-NF-04).
- Restart pending in `gpu-binding` (R5-S-01), as root and unprivileged: setup-vfio, `simulate_reboot`, remove-vfio, `simulate_reboot` (the slot on nouveau), then the rollback of remove-vfio, which stores `reboot_required` true through `InitramfsStep.restart_required` (R6-T-02), gives check #5's WARNING "Restart to apply", check #1's "Restart to apply the rollback of ..." and REBOOT `pending`, and after one more `simulate_reboot` the slot is on vfio-pci and check #5 is OK. The rollback of setup-vfio after its restart leaves the slot on vfio-pci, check #5 OK and check #1's WARNING, and after `simulate_reboot` check #5 gives the ERROR without configuration. Two rollbacks in reverse creation order (R6-H-01, R6-T-01): setup-vfio, `simulate_reboot`, remove-vfio, `simulate_reboot`, setup-vfio, then `rollback --last` twice, which rolls back the second setup-vfio and then the remove-vfio (its image backups were pruned, so its rollback rebuilds the images with the configuration), gives check #5's WARNING "Restart to apply", although the second setup-vfio has the newer txid and is restart-pending too, and after `simulate_reboot` check #5 is OK. A rolled-back re-run does not decide: setup-vfio, a kernel added whose image lacks the configuration (as in the `added-after` case), setup-vfio again, which rebuilds only that image, and `rollback --last`, all before `simulate_reboot`, gives the WARNING "Restart to apply" from the first record. A setup-vfio or remove-vfio record left open by a crash, with the function on nouveau (for remove-vfio set back through `SysfsBuilder.pci()`), gives the ERROR "%(bdf)s is not on vfio-pci while %(txid)s is unfinished" with `action="rollback"`, never "Restart to apply" or a cause; a format-2 setup-vfio record, which is invalid, gives the same ERROR with the `--abandon` advice and no action (R6-T-05). Unprivileged, an `applied` setup-vfio record whose journal entry still says `applying` gives that ERROR with check #1's lag note and the line that names `sudo bluevm-host check`, while root reads the record and gives no such ERROR (R6-H-06). A remove-vfio applied after a restart, then abandoned with `rollback TXID --abandon`, with both configuration files written back by hand and the function on nouveau, gives the ERROR "Early binding did not take effect" with the line "No record shows when the configuration was written ...", although an older setup-vfio record is applied (R6-H-05, R6-T-09).
- The default boot entry in `gpu-binding` (R5-S-04), as root, with the default set through `SysfsBuilder.default_entry()` and booted by `simulate_reboot` (R6-T-04): on a boot of the recorded fallback kernel whose default entry starts the same kernel, the advice to run setup-vfio from a boot of that entry, with `action="setup-vfio"`, where an unprivileged run gives "Restart into the default boot entry" with the line that names `sudo bluevm-host check`; a default entry with `module_blacklist=vfio_pci` on a boot with the same argument, and `"rescue"` as the default on a rescue boot, each give their advice; with the configuration present and the slot on vfio-pci (the default changed after the restart), each of the three default entries gives the WARNING "After a normal restart %(bdf)s stays with its host driver.", as root only, and without configuration (before setup-vfio) none of them adds that WARNING to the ERROR with `action="setup-vfio"` (R6-T-07); with FakeGrubby's `--default-index` scripted to fail for root, the detail says that the default boot entry could not be read (R6-H-02), and with `GRUB_DEFAULT=0` too, there with `default_advice` in place of the grubby call.
- Notes (R5-tests-F-03, R5-tests-F-05): `remove-vfio --dry-run`, unprivileged and as root, and as root `rollback --dry-run` of a setup-vfio record that created the configuration files carry both notes of section 6.2 in the text and in the JSON `notes`; the rollback preview of a remove-vfio record carries neither; the rollback preview of a setup-vfio re-run that found both files current (`config_created` false) carries the neutral note and neither of the two (R6-H-07); the notes do not change the digests.
- The full setup-vfio on a fake root with SELinux enabled (T-01); unprivileged (denying HostFS) and root digests equal for setup-vfio and remove-vfio on `reference_host(fresh=True)` and `reference_host(fresh=False)` (T-02). `reference_host(fresh=False)` holds the golden vfio files, image manifests that hold the configuration (the rescue image excluded) and the slot on `vfio-pci` without DRM nodes (R3-tests-NF-C).

**`test_bluevm_qemuhook.py` (S6)**
- `parse_domain` gives the same result for virtinst's profile XML and for the libvirt-formatted XML from a private test-driver connection (`defineXML`, `XMLDesc`, `undefine` in `finally`; T-26). `managed` is true only for an element that says `managed='yes'`, for a `hostdev`, an `interface type='hostdev'` and an `nvme` source alike (R4-S-03). A `disk type='volume'` gives its pool and volume in `volume_sources` and an `unchecked` entry, and nothing in `block_sources` (R6-H-03).
- `find_marker`: any prefix; absent; URI only in `<description>`; DOCTYPE → None; oversize with the marker in the prefix → exit 1 at prepare; oversize without it → exit 0; a parse error before the marker → exit 0 and a log line; after it → exit 1 at prepare, 0 at started and release (SEC-32).
- `to_kib` unit table; `pages_needed` 12288, 8192 and 24, rounding up; `unsupported-memory` cases; a UUID that fails `UUID_RE` and a PCI address outside the domain, bus, slot or function range give `bad-xml` at prepare (T-19).
- Unhandled operations: exit 0, no stdout, no SimKernel calls, and no `PoolIO`, `Ledger` or syslog constructed (constructor spies, T-18).
- Lifecycle: persistent 0 → 12288 (`starting`) → `running` → 0 after release, ledger deleted, with surplus semantics in SimKernel; manual pages covering the need give `added == 0`. Prepare, started and release each log at least one line to the list logger, and so does a prepare that the guard refuses (section 7.3 step 9, R4-tests-NF-02).
- Compaction once and one retry; failure after it restores the pool, deletes the ledger, exits 1 with numbers, and the following release frees nothing; `EACCES` → `pool-write-failed`, pool restored.
- `low-memory` and `host-too-small` make no write; exact floor boundaries; the overhead estimate from video and shmem sizes (SEC-07).
- Two VMs: A counts while `starting`, not while `running`, not when stale (fake boottime past 900 s), not for another page size; a stale same-uuid ledger is released at prepare.
- State machines (T-06): the `allocating` clamp; `releasing` with P ≤ target, P == pool_at_release and a changed pool; a failure between the write and the ledger delete in release, `free_manual` and `release_stale`, then a rerun lowers the pool exactly once; another VM's pages stay protected after a manual pool change. The same-size case (T-NF-04): VM A's release writes 0 from 12288 and fails before `ledger.delete`; `alloc_manual` of 12288 pages brings the pool back to 12288; then `release_stale` and A's next prepare free nothing, and the manual ledger and its pages stay. `alloc_manual` failing between the write and the `allocated` save leaves `allocating`, and `free` returns exactly the added pages (T-05).
- Locks (T-13): a held lock → `lock-timeout` at prepare via the fake clock, release exits 0 and keeps the ledger, `started` logs after 5 s; a recording lock shows `read_pool`, `pending_need`, `set_persistent` and `save` all inside acquire/release.
- Ledger files: 0600 in a 0700 directory, run directory 0755, lock 0600, under umask 077 and 002; symlinked or wrongly owned directory refused (by `trusted_uid`); corrupt files ignored and kept; format 2 is foreign (not counted, not deleted); no `name` field.
- Guard: every row of the table in 7.7, positive and negative: NVMe controller hostdev; root partition, Windows partition on the same disk, whole disk, ESP, swap partition, btrfs member on a second disk, dm-crypt and md members as block sources; SCSI and storage hostdevs; a writable share of `/boot` (readonly passes); a disk image file passes; a volume is logged as unchecked; USB keyboard by boot protocol and by key bits; a PCI USB controller with a keyboard; a USB mouse passes; a vfio-bound GPU passes; `guard-unverified` for an unresolvable `/dev` path and for inventory errors with a mass-storage hostdev; a domain without the marker is not checked. S-NF-01: an `nvme` disk whose PCI source is the root NVMe controller gives `host-storage`; `disk type='dir'` and `type='vhostuser'`, an `nvme` disk without a PCI source, and hostdevs (capabilities, misc) and (subsystem, mdev) give `guard-unverified`. S-NF-02: a classic Bluetooth keyboard below a USB adapter makes the adapter (USB hostdev) and its controller (PCI hostdev) `host-input`; a keyboard with bustype 0005 on a uhid path marks every adapter; a `uinput` keyboard adds nothing.
- Inventory on the reference host: the NVMe BDF with `/`, `/home`, `/boot`, `/boot/efi`; the chipset USB controller with the keyboard, found both through its boot interface and through `/sys/class/input`; zram and loop are not errors; major-0 btrfs and `/dev/mapper` links resolve.
- `PoolIO`: reads, exact writes to exact files, compaction fallback, tripwire on `/`; every method (`exists`, `read_text`, `listdir`, `resolve`, `meminfo`, `page_sizes`, `default_page_kib`, `read_pool`, `set_persistent`, `compact`, `hugetlbfs_mounted`, `pci_function`) on a tree with absolute, escaping and looping links, an absolute link in an intermediate component included, touches nothing outside the root and never calls `os.path.realpath` (the recorder of `tests/test_bluevm_util.py`, extended to `os.lstat`, `os.readlink`, `os.listdir` and `os.scandir`); differential test against HostFS on random trees (T-10).
- The default logger raises `HookTripwire` (a `RuntimeError`) under each `TEST_ENV_VARS` variable, inside `expect_violations` (section 12.1), and an unhandled operation constructs none (T-NF-08). A `HookTripwire` that `run_hook` turns into exit 1 at prepare is recorded by the violation list (R2-tests-NF-C; moved here from `test_bluevm_fakes.py`, R3-tests-NF-C).
- Constants: `BLUEVM_XMLNS` equals the profile's; `HOST_MIN_KIB` and `HOST_RECOMMENDED_KIB` equal plan's; each `TEST_ENV_VARS` variable alone arms `HostFS("/")` and `PoolIO("/")`.
- The proofs of section 7.9; the header lines (`-IB`); `self_test` JSON with the inventory summary.

**`test_bluevm_hooks.py` (S7)**
- Clean host: two directories, the file, a reload. Apply: mode 0755, packaged bytes, staging in `/etc/libvirt/hooks`, `qemu.d` holding only the final file at every fault point (apply and rollback), label checked, the self-test called exactly as `[HOOK_PATH, "--self-test"]` and run from the copied bytes (a corrupted copy fails and everything is undone), one reload. In a hook copy loaded with `runpy.run_path()` and passed to `watch_hook_namespace()`, a `HookTripwire` from that copy's `PoolIO("/")` is recorded by the violation list (R2-tests-NF-C; moved here from `test_bluevm_fakes.py`, R3-tests-NF-C).
- Strays: `check` reports ERROR; `install-hooks` and `remove-hooks` remove them.
- Second apply "Nothing to do" as root (`plan.satisfied`); an outdated hook is updated with a backup and rollback brings the old bytes back (staged outside `qemu.d`).
- Digests (T-02): install-hooks and remove-hooks, unprivileged (denying HostFS, `/etc/libvirt` unreadable) and as root, on `reference_host(fresh=True)`, on `reference_host(fresh=False)` and with strays present, give equal digests; no stray path appears in `params`. `reference_host(fresh=False)` holds the packaged hook bytes in `qemu.d` with mode 0755 (R3-tests-NF-C).
- Refusals: foreign hook, symlinked directory, missing or old libvirt (`FakeVirtqemud` scripted missing and 6.4.0), `bad-package` (a header without `-IB`), `selinux-hook-denied`, `selinux-hook-unverified` (a scripted transition domain with every permission allowed, and one where only `Q`'s `file:getattr` is denied and `Q` is permissive, as `virtqemud_t` is on F45; one where only `Q`'s `file:open` is denied in an enforcing `Q` gives `selinux-hook-denied`; R1-SEC-NF-01; and a None decision, `env.selinux_create` scripted to return None, with SELinux enforcing; S-R3-01), `from-source-required` (code directory untrusted through `trusted_uid`; the trust walk stops at the fake root and never `lstat`s a path outside it), and `--from-source` accepted and recorded. The same None decision with SELinux disabled (no `/sys/fs/selinux/enforce` in the fake root) gives no SELinux refusal, and the hook is installed (S-R3-01). With SELinux permissive (the enforce file holding `0`, R5-tests-F-10) and with an enforce file that cannot be read (a directory at that path, R5-S-09), the same None decision is refused with `selinux-hook-unverified`.
- A failed self-test or reload is undone (exit 6).
- Crash cases (T-05, T-NF-05): the generated frozen-copy crash matrix (section 12.2, its three runs) of install-hooks, the reload call (`runner:before`/`runner:after` of `systemctl`) included, of remove-hooks, and of the rollback of each; every point is checked against its window, including the reload of `after_undo_all`; on the clean host, a crash between a `DirStep`'s `make_dir` and its `applied` save is rolled back with that directory removed (T-NF-05).
- `remove-hooks`: keeps directories blueVM did not create, warns per ledger as root, works with ledgers, runs beside a non-overlapping open record and beside an invalid `setup-vfio` or `setup-iommu` record, refused with an overlapping open install record and with `record-invalid` beside an invalid `install-hooks` record (R1-SEC-NF-02); it reads the ledgers without `hugepages.lock` and resolves names afterwards (a fake connection that raises while the lock is held; SEC-06); a `connect` that times out shows UUIDs (SEC-18).
- Rolling back an install leaves a clean host; with no active unit nothing is reloaded and the note says "picked up at next start"; the `try-restart` variant refuses `vm-starting` with a starting ledger (SEC-33).
- Checks: `hook` (OK, outdated with formats and sha256 and `action="install-hooks"`, missing with the same action, foreign, strays, run directories), `selinux-hooks` (each outcome, including only `execute_no_trans` denied in an enforcing domain → ERROR, S-NF-06, and a transition domain with every permission allowed → INFO "not verified", with the `remove-hooks` line only when a blueVM hook is installed, while a transition whose only denial is a permissive `Q`'s `file:getattr` → the permissive WARNING carrying the not-verified text, R1-SEC-NF-01; a None decision → INFO "not determinable", with the `remove-hooks` line only when a blueVM hook is installed and SELinux is not disabled, R4-tests-NF-08; a denial in an enforcing domain without a blueVM hook → the WARNING that `install-hooks` refuses, R5-S-pre; unprivileged, with `/etc/libvirt` unreadable, the same denial → that WARNING with the line that names `sudo bluevm-host check`, whether or not the fake root holds the hook, R6-T-10), `host-devices` (INFO list, WARNING on errors), `domain-guard` (OK "Passes the hook's guard"; ERROR for domains with the NVMe controller, an `nvme` disk on the root controller, an unclassified disk type, a USB keyboard, a Bluetooth adapter that carries a keyboard and a Windows partition, defined on a private test-driver connection; S-NF-01, S-NF-02; the ERROR "libvirt refuses to start" for a `managed='no'` GPU-slot function on `snd_hda_intel` and for one bound to no driver, R4-S-06, and not for an `nvme` disk source on a controller that holds no host storage, R5-S-06; the WARNING for GPU hostdevs that say `managed='yes'`, both with the slot on vfio-pci and with it on nouveau, R4-S-03; volumes, R6-H-03, on a private test-driver connection opened from `tests/data/bluevm/hooks/volumes.xml`, whose disk pool holds a volume with the path of the reference host's Windows partition and whose directory pool holds a disk image: a `disk type='volume'` on the first → ERROR `host-storage`, on the second → OK, and one whose volume the connection does not hold → the WARNING that check could not look it up).
- The full install on a fake root with SELinux enabled (T-01).

**`test_bluevm_hugepagecmd.py` (S8)**
- `status` unprivileged (pools, "needs root" for ledgers) and as root (ledgers, names through a fake `connect`, foreign and corrupt files listed), text and JSON; the ledgers are read without `hugepages.lock` (a fake connection that raises while the lock is held; SEC-06), and a `connect` that times out shows UUIDs (SEC-18).
- `alloc`: plan numbers with the floor, confirmation, write-ahead ledger, pool change, `allocated`; refusals `low-memory`, `host-too-small` (boundaries), `manual-exists`, unsupported page size, 1G without mount; the warning below the recommended reserve; a partial allocation restored with exit 6; a signal during alloc leaves a consistent ledger.
- `free`: only manual pages; `vm-starting` with a young starting ledger, allowed once stale; reruns after an interrupted release.
- `free --stale`: libvirt is queried before the lock (the fake connection raises if the hook lock is held); a ledger changed between read and lock is skipped; one created after T is skipped; an active uuid is kept; an inactive one is freed; foreign files are kept; unreachable libvirt is a refusal; a domain query that never returns (`call_with_deadline` scripted to raise `LibvirtTimeout`) is the `libvirt-unreachable` refusal with nothing changed (SEC-18); after an interrupted release and a same-size `alloc` (T-NF-04), `free --stale` frees nothing.
- `HOOK_CODE_TEXT` keys and field names equal `MESSAGES`; the `hugetlbfs` and `hugepages-capacity` checks; check #11, `alloc` and `free` call no libvirt function and print nothing while `hugepages.lock` is held (the raising fake connection; SEC-06).

**`test_bluevm_hostclient.py` (S9)**: `build_argv` exactly; rejected metacharacters, paths, unknown options, bad BDF and TXID; `helper_path` installed and trusted, untrusted (`HelperUnavailable`), source tree without and with `BLUEVM_DEV_PKEXEC=1`; spawn kwargs (exact env, `stdin=DEVNULL`, no shell, 120 s for previews, no timeout for apply, never a kill); exit mapping 126, 127, 10, 0, 6 and bad JSON; the default spawn raises under the tripwire; `read_history` with and without a journal, and with the journal-only states `interrupted`, `lost` and `invalid`; `GUI_ACTIONS["setup-vfio"]` is False.

**`test_bluevm_policy.py` (S9)**: the policy rules of 9.1 including the DTD header and `exec.argv1 == SUBCOMMANDS` (S1's `test_bluevm_registration_policy` already checks the static rules and that `exec.argv1` is a superset of `SUBCOMMANDS`); the three `%files common` lines after the `# blueVM:` comment; `data/bluevm/meson.build` installs the wrapper (`PYTHON`, `PKGDIR`, mode), the policy (`BINDIR`) and the tmpfiles entry (renamed `bluevm.conf`); the tmpfiles content.

**`test_bluevm_tooltranscripts.py` (S2 for grubby, S13 for the other tools)**: `FakeGrubby` replays 38 of the cases that the trial recorded with the real grubby (section 19.8). After every call the exit status, the output, `--info=ALL`, `--default-index` and the files are the recorded ones; only what the shell itself says about a damaged `/etc/default/grub` is left out. `parse_grubby_info` reads from every recorded `--info=ALL` what the boot entries hold. Every file in `tests/data/bluevm/tools/` is small, names the package of its tool and holds no machine id, UUID, network address or home directory of a real computer, only the two placeholder ids. A recording is never edited to make a test pass.

### 12.4 Hook proofs

Section 7.9 (static, runtime, executable, stdout), in `test_bluevm_qemuhook.py`.

### 12.5 End-to-end flow and read-only matrix (`tests/test_bluevm_hostflow.py`, S12)

All through `hostcli.main` on one fake host (T-11):
1. `reference_host(fresh=True)`, start tree recorded.
2. `check` exits 5 with the actions `setup-vfio` (for `gpu-binding:0000:01:00.0`) and `install-hooks`.
3. `setup-iommu --yes` reports "Nothing to do" (AMD with IVRS).
4. `setup-vfio --gpu 0000:01:00.0 --yes`; `simulate_reboot(env.clock())`, which puts `btime` after the record's `applied_at`; the slot is on vfio-pci without DRM nodes.
5. `install-hooks --yes`.
6. The installed hook bytes, loaded with `runpy` and passed to `watch_hook_namespace()` (section 12.1), against `PoolIO(fake root)` (SimKernel) with a list logger (T-NF-08), run prepare, started and release with `profile-default.xml` (UUID filled in): the pool goes 0 → 12288 → 0.
7. `check` exits 0: every result is OK or INFO, because the reference host is all-OK by construction (section 12.2) and step 4 left no applied record with `applied_at` after `btime`, while the install-hooks record of step 5 needs no restart, so no record is restart-pending (section 5.6) and check #1 has no "Restart to apply" WARNING; the failure message lists every result id that is not OK or INFO (T-11, T-NF-10).
8. `rollback --last` twice, then `simulate_reboot(env.clock())`: `host_tree()` equals the start.

Read-only matrix (T-12): `check`, `check --setup-only`, `history`, `history TXID`, `hugepages status` and every changing command with `--dry-run`, each privileged and unprivileged, through `assert_read_only` (`tree_snapshot(exclude=())` unchanged, no mutating call, no PoolIO/Ledger write, one JSON object with `--json`). For each transactional command every change id of the JSON plan matches a pattern of `txn.OPERATION_CHANGE_IDS` for its operation, on the fresh and on the configured reference host (R1-SEC-NF-02).

### 12.6 Gate (run in WSL; T-23)

Plain commands from the repository root, with no helper outside the repository (T-NF-11):
```
export PYTHONDONTWRITEBYTECODE=1                            # no __pycache__ in the checkout
python3 -m pytest -p no:cacheprovider tests/test_bluevm_*.py -q                    # all blueVM tests, no skips
python3 -m pytest -p no:cacheprovider tests/test_dist.py -k "not appstream" -q     # POT strings; appstream-util is absent in WSL
python3 -m pytest -p no:cacheprovider tests -q              # judged as a delta against the PROGRESS baseline
python3 -m pytest -p no:cacheprovider -p tests.bluevm_propcheck tests/test_bluevm_*.py -q
ruff check / black --check / codespell on the new and changed files, plus ./bluevm-host and data/bluevm/bluevm-host.in
pylint through meson where available, judged as a delta against the recorded upstream failures
git ls-files -s bluevm-host | grep -q '^100755 ' || { echo "run once: git update-index --chmod=+x bluevm-host"; false; }   # reads the index only
meson setup + meson install --destdir <tmp>; compare the installed file list with %files
```
`tests/bluevm_propcheck.py` (S1, blueVM-owned) is a pytest plugin: it records every `XMLProperty` read and write during the run and, at session end, fails the session when a property declared in a `virtinst.bluevm` module was never read or set. Upstream's `tests/test_checkprops.py` checks this only after a full suite run, so the plugin gives the same check for the blueVM tests alone. Its own test (in `test_bluevm_registration.py`) calls the plugin's session-end check with a recorded set that lacks one declared property and expects the failure, and with a complete set and expects none.

---
## 13. Work order: slices

**Ownership.**
- Each slice owns the files listed for it. Slices that can be developed in parallel never own the same file.
- `virtManager/bluevm/hostcheck.py` is changed in S1 and again in the optional S10; S10 starts only after S1 has merged, so the ownership is sequential.
- `tests/test_bluevm_fakes.py` is S1's file. S2 adds its `FakeGrubby` item and S5 its `FakeLsinitrd` item (section 12.3). No other slice adds to it, and S5 depends on S2, so S5 starts only after S2's item has merged and this ownership is sequential too. Every other slice tests its part of the fakes in its own test file (R3-tests-NF-C, R4-tests-NF-06).
- The shared registries of section 1.2 are coordinator-owned:
  - the `virtinst/bluevm/meson.build` source list;
  - the `po/POTFILES` block;
  - `hostcli.SUBCOMMANDS` and `hostcli.CHECK_PROVIDERS`;
  - `txn.STEP_KINDS`;
  - the slice sections of `tests/bluevm_fakes.py`.
- Each slice's handoff names its registry lines, and the coordinator adds them at merge. The registration, policy and `STEP_KINDS` tests are data-driven, so they are green after every merge, not only after the last one (T-08).

**Operation module interface.**
- Transactional commands provide `inspect(env, args) -> snapshot` and `plan(snapshot, args) -> Plan`.
- The others provide `run(env, args, out) -> exit code`.
- `hostcli` imports the module named in `SUBCOMMANDS` lazily, so a subcommand appears in the parser only once its slice has merged.

| Slice | Files | Depends on | Done when |
|---|---|---|---|
| **S1** framework, `check`, packaging | `bluevm-host`; `data/bluevm/bluevm-host.in`, `data/bluevm/meson.build`, `data/bluevm/org.bluevm.host.policy.in`, `data/bluevm/bluevm.tmpfiles.conf`; hook lines in `data/meson.build` and `virt-manager.spec.in`; `virtinst/bluevm/hostcli.py`, `virtinst/bluevm/hostrun.py`, `virtinst/bluevm/hostfs.py`, `virtinst/bluevm/hostcheck.py`, `virtManager/bluevm/hostcheck.py`; `tests/bluevm_fakes.py` (base, with the registries `SIMULATORS`, `ENV_SEAMS` and `HOST_DEFAULTS`, `FakeClock`, and the isolation fixture's violation list with `VIOLATION_CLASSES`, `expect_violations` and `watch_hook_namespace`), `tests/bluevm_propcheck.py`, `tests/test_bluevm_fakes.py`, `tests/test_bluevm_hostcli.py`, `tests/test_bluevm_hostrun.py`, `tests/test_bluevm_registration.py`, `tests/test_bluevm_hostcheck.py`, `tests/test_bluevm_util.py`, `tests/data/testdriver/bluevm-ref.xml` | none | `hostcli.main(["check"], env=make_env(tmp_path, connect=<a test-driver connection on bluevm-ref.xml>))` and the same with `["check", "--json"]`, on `reference_host()`, print the documented text and JSON and exit 0, 4 or 5 (T-NF-06; the script itself has no URI or root option). The host checks run, plus the `CHECK_PROVIDERS` mechanism, tested with a test provider. No URI option exists, and the four URI attacks exit 2 without a connection. The prologue (signal reset and lowered limits included, asserting in both capability branches, so it passes as root in WSL and in the CI container; R2-tests-NF-A), runner-template, RealRunner (constructor tripwire, real child exiting 1), `HostEnv` missing-field and tripwire-matrix tests pass, and the denying HostFS follows the kinds of section 12.1. The isolation fixture's violation list fails a test whose code under test caught a harness violation (R2-tests-NF-C), and `FakeClock` and `recover()` keep fake time moving forward across a simulated crash (R2-tests-NF-B). The gate runs with plain commands and the propcheck plugin, and its mode check of `./bluevm-host` only reads the index; S1's handoff stages the file once with mode 100755 (R1-tests-NF-E). The isolation fixture is active in every new test module, and its self-test shows allowed `sys.executable` children running with the default `close_fds=True` (R1-tests-NF-A). `root` is a `HOST_TOUCHING_FIELDS` field (R1-tests-NF-B), and the tripwire matrix's recording shim covers every call listed in section 12.1 (R1-tests-NF-C). The existing hostcheck and util tests pass, and so do the UI tests where GTK is available. ruff, black and codespell are clean on the new files, including `./bluevm-host` and the template. `test_validate_pot_strings` passes. The CI RPM build passes with the three `%files` lines. |
| **S2** inspection and core checks | `virtinst/bluevm/hostinspect.py`, `virtinst/bluevm/setupcheck.py`, `tests/test_bluevm_hostinspect.py`, `tests/test_bluevm_setupcheck.py`; fakes section S2 (`FakeModprobe`, `FakeGrubby` with its stored default entry and `SysfsBuilder.default_entry`, `FakeVirtqemud`); the `FakeGrubby` item of `tests/test_bluevm_fakes.py`; since the S2 review also `CheckResult.note` in `virtinst/bluevm/hostcheck.py` and the text of `CommandTimeout` in `virtinst/bluevm/hostrun.py`, with their tests | S1 | Every S2 check id gives the documented status on four fixture sets: the fresh reference host, a configured host, the negative fixtures, and unprivileged runs with the denying HostFS. No unprivileged run hits `RootOnlyRead`; unprivileged `installed_kernels` returns sizes and `boot_snapshot` reports UKIs as "needs root" without calling FakeGrubby. As root `boot_snapshot` reports the default entry that `SysfsBuilder.default_entry()` set, entry 0 without it, and `default_index` None with a reason when `--default-index` is scripted to fail (R6-T-04, R6-H-02) or `GRUB_DEFAULT` is not `saved`, then with `default_advice` too. The exec check covers `execute_no_trans` and the transition case, including the caller's `read`, `open` and `getattr`, `fd:use` and the pipes, and reports a separate domain as not verified (R1-SEC-NF-01); `package_managers` separates `busy` from `commands` and `daemons`. `pci_devices` plus `detect.gpus_from_devices` reports the RTX slot as `IOMMU_READY`. No advice text suggests permissive mode, `setsebool`, `virt_hooks_unconfined`, disabling Secure Boot or `amd_iommu=on`. |
| **S3** engine, safe writes, history and rollback | `virtinst/bluevm/hostwrite.py`, `virtinst/bluevm/txn.py`, `virtinst/bluevm/txncmd.py`, `tests/test_bluevm_hostwrite.py`, `tests/test_bluevm_txn.py`; fakes section S3 (`FakeRestorecon`, xattrs, the `writer` and `labeler` seams) | S1 | Every HostWriter fault point leaves the original file and no temp file, and `qemu.d` holds only final files. Failure or cancel at every step and phase exits 6 and returns the start tree. An undo failure exits 7, and the rollback after it can be resumed. The generated frozen-copy crash matrix (its apply, restore and rollback runs, each window read from disk) passes with each window's outcome (section 12.2): before the txid directory exists nothing of the run is left; before the first record write the next apply succeeds and removes the orphan; with an open record `check` exits 5, the next apply exits 8 and rollback restores the start tree; a rollback interrupted at any point runs again to the start tree without a `drift` refusal, and a `DirStep` crashed between `make_dir` and its `applied` save is undone (T-NF-05). The tests of `crash_points()` and of the engine's violation list pass in `tests/test_bluevm_txn.py` (R3-tests-NF-C). `check` and `history` agree with the records after crashes, exit 6, exit 7, rollback and `--abandon`, and root and unprivileged runs list the same `interrupted` and `lost` txids (R1-tests-NF-D); invalid records block every changing command except `--abandon` and the emergency exits outside their operation's `OPERATION_CHANGE_IDS` class (R1-SEC-NF-02); several blocking records never lock each other: no record refuses another's `--abandon`, an open record's rollback is refused only by an overlapping blocking record, and records store their `change_ids` (S-R2-01); derived steps run under the step rule in `after_undo_all`; package-manager daemons never fail a restore. These tests pass: open records and emergency exits, `--abandon`, drift, ordering, txid collision, the plan change at rollback, the lock with a fake clock, the lazy `STEP_KINDS` subprocess test, and the SELinux-enabled fake root. `history` and `rollback` print text and JSON and pass `assert_read_only` for their read paths. Check #1 and `history` show restart-pending `applied` and `rolled-back` records alike as root and unprivileged, through `txn.restart_pending()`, which, like `txn.last_change()` and `txn.latest_change()`, orders records by their last change and not by txid; a rollback stores `reboot_required` from the `restart_required` of the steps it undid; `rollback` of a closed record whose journal entry lags behind it brings the journal up to date; and the rollback preview carries the steps' `undo_notes()` outside the digest (R5-S-01, R5-tests-F-03, R6-T-01, R6-T-02, R6-H-06). |
| **S6** hook engine | `virtinst/bluevm/qemuhook.py`, `tests/test_bluevm_qemuhook.py`; fakes section S6 (`SimKernel`, the `pool_io` and `ledger` seams, the `VIOLATION_CLASSES` entry for `HookTripwire`, `SysfsBuilder.input_device` and `bluetooth_adapter`) | S1 | The dispatch, stdout and exit-code rules hold, including `find_marker` and oversize. The allocating and releasing state machines lower the pool exactly once after any interruption and never free another ledger's pages, the same-size case included. Every guard row passes, positive and negative, including `nvme` disks, unclassified disk and hostdev types and Bluetooth keyboards. A `disk type='volume'` source lands in `volume_sources` and `unchecked`, never in `block_sources` (R6-H-03). The inventory of the reference host is correct. No PoolIO method reads outside its root. The default logger is tripwired, and every `HookTripwire` is recorded by the violation list even when `run_hook` catches it, as a test in `tests/test_bluevm_qemuhook.py` shows (R2-tests-NF-C, R3-tests-NF-C). The static, runtime, executable and stdout proofs pass. The constant-equality tests pass. The libvirt-formatted XML from a private test-driver connection parses like virtinst's, `managed` of each PCI device included (R4-S-03). |
| **S5** `setup-vfio` / `remove-vfio` | `virtinst/bluevm/vfio.py`, `tests/test_bluevm_vfio.py`, `tests/data/bluevm/vfio/*.conf`; fakes section S5 (`FakeDracut`, `FakeLsinitrd`, `SysfsBuilder.leftover` and `running_kernel`, the `simulate_reboot` binding rules and running kernel, the vfio part of `reference_host(fresh=False)`); the `FakeLsinitrd` item of `tests/test_bluevm_fakes.py` | S2, S3, S6 | The golden files match, and every refusal code is tested. Apply and verify work with FakeDracut and FakeLsinitrd. A failure, cancel or frozen-copy crash on any kernel (the generated matrix, setup-vfio and remove-vfio) ends with the images restored byte for byte. Rollback works after a kernel was added (`added-after`, rebuilt and verified) and after two kernels were removed. Leftover temp images are swept before the next build, with ages from the fake clock and independent of the wall clock, as the fake-time tests in `tests/test_bluevm_vfio.py` show (R2-tests-NF-B, R3-tests-NF-C), and the temp image of the step's own failed or interrupted `dracut` call is removed by the restore or rollback whatever its age (S-R2-02). An open remove-vfio record beside an invalid setup-iommu record is rolled back and the invalid one abandoned, in both orders (S-R2-01). A `dracut` or `kernel-install` that runs during a restore or rollback is waited for, at most 300 s, and never raced: its temp file and the image stay untouched, and the run ends with exit 7 and manual steps when it does not finish (R1-SEC-NF-03). The record stores `fallback`, which is never the running kernel and is kept on a re-run from another boot (R6-T-11); as root `fallback-default` refuses a plan that would leave the default entry without early binding, and `default-entry-unknown` refuses whenever root cannot read the default entry (R6-H-02, R6-T-06); and `gpu-binding` reports the fallback without a permanent warning (R5-S-04). `InitramfsStep.restart_required` is true, so the rollback of remove-vfio is restart-pending (R6-T-02). Unprivileged and root digests are equal on both reference hosts. Retention prunes the older backups and the preview says so. The lost backup → `--abandon` → `remove-vfio` path works. A second run changes nothing. The reference plan contains only the RTX slot ids. The `gpu-binding` check, with its variants for a function that is not on vfio-pci (no configuration, an open or an invalid record, a restart pending after setup-vfio, after the rollback of remove-vfio and after two rollbacks out of txid order, and early binding that did not take effect, with each cause and the default-entry advice, as root and unprivileged; O-W17, R4-S-01, R4-tests-NF-04, R5-S-01, R5-S-04, R6-H-01, R6-T-01, R6-T-05), the notes of remove-vfio and of a setup-vfio rollback, the neutral note of a re-run's rollback included (R5-tests-F-03, R6-H-07), and the SELinux-enabled run pass. |
| **S7** `install-hooks` / `remove-hooks` | `virtinst/bluevm/hooks.py`, `tests/test_bluevm_hooks.py`, `tests/data/bluevm/hooks/volumes.xml`; fakes section S7 (self-test handler through `runpy`, the hook part of `reference_host(fresh=False)`) | S2, S3, S6 | Plan, apply, verify, the self-test of the copied bytes (loaded through `watch_hook_namespace()`, which records a `HookTripwire` raised in the copy, as a test in `tests/test_bluevm_hooks.py` shows; R2-tests-NF-C, R3-tests-NF-C) and the reload work. A second run changes nothing. Unprivileged and root digests are equal for install-hooks and remove-hooks. The generated crash matrix of both commands, the reload included, passes. `remove-hooks` follows the hook-lock rule. These are refused: a foreign hook, unsafe paths, missing or old libvirt, a bad package header, `selinux-hook-denied`, `selinux-hook-unverified` (also when a transition's only denials come from permissive domains, R1-SEC-NF-01, and when no decision can be read while SELinux is enforcing or permissive, or its state cannot be read, S-R3-01, R5-tests-F-10, R5-S-09) and `from-source-required`; with SELinux disabled, a decision that cannot be read installs the hook. A failed self-test or reload is undone. An update rolls back to the old bytes. `remove-hooks` removes strays and works with ledgers and beside unrelated open or invalid records (R1-SEC-NF-02). `qemu.d` holds only final files at every fault point. The `hook`, `selinux-hooks`, `host-devices` and `domain-guard` checks pass, including the `domain-guard` WARNING for GPU hostdevs that say `managed='yes'` and its ERROR for a `managed='no'` device that is not on vfio-pci (R4-S-03, R4-S-06), its ERROR for a volume of a test-driver pool on the host disk and its WARNING for a volume it cannot look up (R6-H-03), and the unprivileged `selinux-hooks` WARNING for a denial when `/etc/libvirt` cannot be read (R6-T-10). |
| **S8** `hugepages` commands | `virtinst/bluevm/hugepagecmd.py`, `tests/test_bluevm_hugepagecmd.py` | S1, S3, S6 | `status`, `alloc`, `free` and `free --stale` pass with SimKernel and a fake connection. The fake connection proves that no libvirt call happens under the hook lock, in each of these commands and in check #11. A libvirt timeout in `free --stale` is a refusal with nothing changed. A partial allocation is restored. The `vm-starting` refusal and the floors are tested at their boundaries. Every hook code has a translated text with the same fields. |
| **S4** `setup-iommu` | `virtinst/bluevm/bootargs.py`, `tests/test_bluevm_bootargs.py` | S2, S3 | The whole planner table is tested, it agrees with check #4 on every row of its rule table (section 12.3), and no input ever produces `amd_iommu=on`. With FakeGrubby, apply, verify and rollback work, including these cases: the rescue entry, a seeded `/etc/kernel/cmdline`, `igfx_off`, duplicates, `entries-differ`, `entry-value`, a partial failure, a frozen-copy crash (on the seeded-file, `off` → `on` and `igfx_off` fixtures, a crash between the inverse ALL call and the seed removal included, each resumed to the start tree without `drift` or a second grubby call; T-NF-05), and two kernel updates before the rollback. The replacement fixtures keep the replaced token last and assert it, and hold no `iommu=off` (R4-S-09), so their rollback returns the start tree byte for byte; with the token in the middle, the rollback is checked as token multisets with `args_tree()` (DV-18, R3-tests-NF-A). The rollback preview lists a seeded `/etc/kernel/cmdline` as "Remove", or "Keep" after an edit of a key the change does not touch, and never as "Already undone" while the file exists, also when the rollback resumes between the inverse ALL call and the seed removal (R3-tests-NF-B); in the JSON preview that decision is the line's action and params (R4-S-10). On the `off` → `on` fixture, an edit of the replaced value back to `intel_iommu=off` gives "Remove", and an edit to another value gives the `drift` refusal (R5-tests-F-09, R6-T-03). `KernelArgsStep.restart_required` is true, so the rollback is restart-pending (R6-T-02). The recovery text is generated from the actual token sets, and its inverse command is stored, printed and restores the entries. The unprivileged and root digests are equal. |
| **S9** pkexec client and policy test | `virtinst/bluevm/hostclient.py`, `tests/test_bluevm_hostclient.py`, `tests/test_bluevm_policy.py` | S1, S3, S4, S5, S7, S8 | The hostclient tests pass: exact argv and spawn arguments, no privileged timeout, the developer opt-in, the tripwired default spawn, and `GUI_ACTIONS["setup-vfio"]` False. The policy's `exec.argv1` set equals `SUBCOMMANDS`. The DTD, defaults, `%files` lines and tmpfiles content are as specified. Where meson is available, `meson install --destdir` installs `bin/bluevm-host` (mode 0755, the shebang `#!/usr/bin/python3 -IB` also when `PATH` has `/usr/sbin` first, as in an RPM build in CI, pkgdir substituted), the policy with the substituted path and `lib/tmpfiles.d/bluevm.conf`, and the installed list matches `%files`. |
| **S12** end-to-end flow | `tests/test_bluevm_hostflow.py` | S4, S5, S7, S8 | Section 12.5 passes: check → setup → hook lifecycle → check (exit 0, all OK or INFO) → rollback returns the start tree. The read-only matrix passes for every command, privileged and unprivileged, and every transactional plan's change ids lie in its operation's `OPERATION_CHANGE_IDS` class (R1-SEC-NF-02). |
| **S11** docs and status | `docs/BLUEVM-HOST.md`, `docs/PROGRESS.md`, `docs/ARSITEKTUR.md` | S1–S9, S12 | The user guide (Indonesian, O-13) covers every command, the exit codes and recovery: the rescue entry, the generated GRUB text, `rollback`, `rollback --abandon`, `remove-hooks`, `remove-vfio`, the boot-VGA and SSH advice, and manual removal of every artifact (section 11.6), including the inverse kernel-argument command for every token combination (section 6.1) and how long a fallback kernel lasts (section 6.2). It also covers what backups contain and the checklist of section 14. PROGRESS marks items only as "diimplementasikan" or "lulus tes sintetis", never as verified on hardware. ARSITEKTUR is updated for the start flow (DV-5: its component row on libvirt, start-flow steps 4 and 7 and the "Konfigurasi VM target" sample; if wizard slice W6 merged first and made these edits, S11 only checks them), the location table (`./bluevm-host`, `data/bluevm/`, `tests/bluevm_fakes.py`) and the deviations of section 15. |
| **S10** GUI "Fix..." dialog (optional) | `virtManager/bluevm/hostsetup.py`, `ui/bluevm-hostsetup.ui`, `virtManager/bluevm/hostcheck.py`, `virtManager/bluevm/meson.build`, `ui/meson.build` (one line in the existing `# blueVM:` block), `tests/test_bluevm_ui.py` | S2, S9; S4, S5 and S7 for useful actions | The Fix button appears only for results with an action allowed by `GUI_ACTIONS`, and only on local connections. These paths work with a fake spawn: preview, apply (not cancellable), authentication cancelled (126), not authorized (127) and plan changed (10). The `.ui` file needs at most GTK 3.22 and passes the registration test. setup-vfio stays hidden until H-9 is verified. |
| **S13** tool-transcript replay (after the hardware run) | `tests/data/bluevm/tools/*`, `tests/test_bluevm_tooltranscripts.py` (both exist since S2's correction with the grubby sample, section 19.8; S13 adds the other tools) | S2, S4, S5, S7, and checklist part J on the owner's host | Each captured and redacted transcript is parsed by the production parser and reproduced by its simulator. Any difference is fixed in the parser or the simulator, never by editing the transcript. |

**Order.** Merge in this order:
1. S1.
2. S2, S3 and S6, developed in parallel.
3. S5, S7, S8 and S4. Each can start as soon as its dependencies have merged, but they merge in this order. setup-vfio and the hook are what the AMD reference host needs; setup-iommu does nothing there.
4. S9.
5. S12.
6. S11.

S10 is optional and comes after S9. S13 comes after the owner's hardware run. After each merge the coordinator runs the gate of section 12.6.

---

## 14. Manual validation checklist for the owner's Fedora 45 host

On 22 Dec 2026 only some read-only commands of steps A.1, A.2, A.5, A.7 and A.11 were run, as a normal user (results in [PROGRESS](../PROGRESS.md#rencana-kerja-sampai-pindah-ke-fedora)). Nothing else here has been run, and the later parts compare with part A, so run part A completely. Record every result in docs/PROGRESS.md as verified on real hardware ("terverifikasi di hardware nyata"), with the date, kernel, libvirt version, BIOS version and BIOS settings. Before part C, make sure there is a second way to log in (SSH from another machine, or a text console), and keep the monitor on the motherboard output.

**What every part assumes about this host** (as found on 22 Dec 2026):
- **`virsh` means the system instance** (R7-H-10). Every command below says `virsh -c qemu:///system`. The owner's user is in `wheel` but not in `libvirt`, so polkit asks for the administrator password; `sudo virsh -c qemu:///system ...` works too. A bare `virsh` of a normal user connects to `qemu:///session`, where the blueVM VMs and the domains that `check` reads do not exist, so a test domain defined there makes `check` look clean.
- **Fedora has an SSD of its own** (119 GB NVMe). The other NVMe SSD (512 GB, shown by `lsblk` as 476.9G) holds one partition that Fedora does not recognise. That does not mean that it is empty: it may be the owner's Windows data, because this PC's Windows was installed in the AMD RAID mode, which Linux reads without the RAID layer. Fedora does not use that SSD, so the guard of section 7.7 does **not** protect it: a VM that gets it as a disk starts and can overwrite it. No step names it. Never put it into a VM, a test domain or a test XML.
- **Names like `nvme0n1` are not stable.** The two SSDs swapped names between two boots of the same day, and a `/dev/disk/by-id/` name shows a model and a serial number, not a size. The step that needs Fedora's SSD (part E step 7) finds it from the mounted EFI partition at that boot and checks its size.
- **Both NVMe SSDs, the SATA controller, the LAN and the chipset USB controller (`02:00.0`) share IOMMU group 1**, and the CPU's USB controllers share group 2 with the iGPU. The RTX is the only PCI device of this host that can go to a VM.

**Never detach the card by hand** (R7-H-03). `virsh nodedev-detach` on the RTX, or an unbind through sysfs, while the desktop runs is the runtime detach that D-01 avoids [F: 3.3], and it can freeze the host. No step asks you to do it by hand, also when a message of libvirt asks for it. Part I makes libvirt do it once, on purpose; it is skipped by default, and its warning comes first.

**A. Read-only baseline, before any change**
1. Protections and IOMMU (H-1, H-2):
   - `getenforce` prints Enforcing, and `mokutil --sb-state` reports SecureBoot enabled.
   - Record `cat /sys/kernel/security/lockdown`.
   - Run `ls /sys/firmware/acpi/tables/IVRS`.
   - Count the groups with `ls /sys/kernel/iommu_groups | wc -l`.
   - Record `cat /sys/kernel/iommu_groups/*/type | sort | uniq -c`.
   - Record the BIOS IOMMU setting.
   - Save `getsebool -a > ~/bluevm-sebool-before.txt` and `sudo semanage permissive -l > ~/bluevm-permissive-before.txt`.
2. GPU drivers and display (H-17):
   - `lspci -nnk -d 10de:` and `ls /sys/bus/pci/devices/0000:01:00.0/drm`.
   - `boot_vga` of the iGPU and of the RTX, and `ls -l /dev/dri/by-path/`.
   - `sudo fuser -v /dev/dri/*` shows which processes hold the NVIDIA nodes.
3. Initramfs (H-3): `sudo lsinitrd | grep -E 'nouveau|simpledrm|vfio'`, and the plymouth `UseSimpledrm` setting.
4. Boot configuration (H-4):
   - `rpm -qf /usr/bin/grubby`, `ls -l /etc/kernel/cmdline` and `ls -ld /boot/loader/entries`.
   - `ls -ld /boot/efi`, `findmnt -no OPTIONS /boot/efi` (whether the vfat ESP is mounted with `umask=0077`, which makes it root-only as `ROOT_ONLY_PATHS` assumes; T-NF-02) and `ls -l /boot/initramfs-*` as a normal user (the images are listed with sizes but cannot be read).
   - `grep -E 'BLSCFG|CMDLINE|DEFAULT' /etc/default/grub` (with the `GRUB_DEFAULT` and `GRUB_SAVEDEFAULT` lines, if set; R6-H-08) and `sudo grubby --info=ALL`.
   - `sudo grubby --default-index` and the kernel of that entry, which setup-vfio compares with its fallback as root (`fallback-default`, R5-S-04), and `uname -r`.
   - The rescue entry: `ls /boot/*rescue*`, `sudo file /boot/vmlinuz-0-rescue-*` (its kernel version), and `ls /lib/modules` (whether the rescue kernel still has modules).
5. libvirt (H-5, H-7):
   - `rpm -q libvirt-daemon-kvm libvirt-daemon-config-network edk2-ovmf swtpm-tools`.
   - `systemctl is-enabled virtqemud.socket` and `id -nG`.
   - `ls -ld /etc/libvirt /etc/libvirt/hooks`.
6. SELinux and the hook domain (H-6, H-24):
   - `matchpathcon /etc/libvirt/hooks/qemu.d/bluevm /run/bluevm`.
   - `sudo semanage permissive -l | grep virtqemud`.
   - If setools-console is already installed: `sesearch -A -s virtqemud_t -t virt_hook_t -c file -p execute,execute_no_trans` and `sesearch -T -s virtqemud_t -t virt_hook_t -c process` (whether a domain transition exists; S-NF-06).
   - Compare with the `selinux-hooks` line of `sudo ./bluevm-host check`.
7. Memory baseline (H-11):
   - `grep -E 'MemTotal|MemAvailable|HugePages_|Hugepagesize' /proc/meminfo` on an idle desktop and with the usual applications open.
   - `cat /proc/pressure/memory`, `zramctl`, `systemctl status systemd-oomd` and `oomctl`.
8. Not a container: `systemd-detect-virt` and `systemd-detect-virt --container` both print `none`.
9. Host inventory (H-23):
   - `findmnt -rno SOURCE,TARGET,FSTYPE`, `cat /proc/swaps` and `lsblk -o NAME,MAJ:MIN,TYPE,FSTYPE,MOUNTPOINTS`.
   - `ls /sys/fs/btrfs/*/devices` and `readlink -f /sys/class/block/nvme*n1` (which PCI address each SSD has at this boot).
   - `lsusb -t` and `ls -l /dev/input/by-path/`.
   - Bluetooth (S-NF-02): `ls -l /sys/class/bluetooth/`, `grep -l 0005 /sys/class/input/input*/id/bustype` and `readlink -f` of each matching input device, with a Bluetooth keyboard connected if one is used.
   - Compare with the `host-devices` line of `sudo ./bluevm-host check`.
10. rpm lock and package daemons (H-21): `rpm --eval '%{_rpmlock_path}'` and `ls -l` of that path; on an idle desktop, after GNOME Software has run, `pgrep -a 'packagekitd|dnf5daemon'` (whether the daemons stay resident while idle; S-NF-07).
11. Run `./bluevm-host check` and `sudo ./bluevm-host check`. Compare the results with steps 1–10. The root run from the checkout prints the untrusted-code warning.

**Install blueVM, before part B.** Parts B to I run the installed `bluevm-host`: root should not run code from a checkout that a normal user can change (SEC-17), and `install-hooks` refuses it without `--from-source`. With the owner's go-ahead, install the packages `virt-manager` and `virt-manager-common` that were built from the pushed commit. They replace Fedora's packages of the same name, and their epoch keeps `dnf upgrade` from putting those back (section 11.3).
- `rpm -q --qf '%{NAME} %{EPOCH}:%{VERSION}-%{RELEASE}\n' virt-manager virt-manager-common` shows epoch 1 for both, and `bluevm-host --version` prints the version. Repeat this after every `dnf upgrade` during the checklist.
- Record the commit that the packages were built from, and the build time: `rpm -q --qf '%{NAME} %{BUILDTIME:date}\n' virt-manager virt-manager-common`. A later build has the same version and release, so `dnf install` answers "Nothing to do" and leaves the old root helper in place (section 11.3). Install a later build with `sudo dnf reinstall <files>` and check that the build time changed. If the hook was installed, also run `sudo bluevm-host install-hooks` again.
- Undo: `sudo dnf distro-sync virt-manager virt-manager-common` brings Fedora's packages back. Once parts C and D have run, first run `remove-hooks` and `remove-vfio` (section 11.6).

**B. setup-iommu.** Run `sudo bluevm-host setup-iommu --dry-run`. On the AMD host with IVRS present it prints "Nothing to do". If not, record what the BIOS needed.

**C. setup-vfio** (H-8, H-9, H-13, H-18, H-22)

**Before step 2, prove that this PC can start without early binding.** With a rescue entry, setup-vfio rebuilds the image of every installed kernel (section 6.2), so at the restart of step 3 the rescue entry is the only one it has not changed.
- Boot the rescue entry once and check that the desktop comes up. If the GRUB menu does not appear with Esc, `sudo grub2-editenv - unset menu_auto_hide` shows it at every start; `sudo grub2-editenv - set menu_auto_hide=1` hides it again.
- Restart normally and check that `sudo grubby --default-index` still names the entry of A.4.
- Log in once through the second way in, and keep the Fedora USB stick at hand.
- If there is no rescue entry, or it does not start, stop here: do not run setup-vfio.
- This proof holds only while `/lib/modules` still has the directory of the rescue kernel (its version is recorded in A.4). After a kernel update, look again before step 7, part E step 8 and part I. If the directory is gone, start the rescue entry once more before the change; if it no longer starts, postpone the step.

Steps:
1. Compare the digests of `bluevm-host setup-vfio --dry-run --json` and `sudo bluevm-host setup-vfio --dry-run --json`.
2. Run `sudo bluevm-host setup-vfio`. While dracut runs, `systemd-inhibit --list` shows the bluevm-host block inhibitor (H-22).
   - Record the free space in `/boot`, the backup size under `/var/lib/bluevm` and the dracut time.
   - Check `sudo lsinitrd -f /etc/modprobe.d/bluevm-vfio.conf`.
   - Record the exact `rd.driver.pre` value in `/etc/cmdline.d/20-force_drivers.conf`.
3. Reboot. If the desktop does not come up, restart, choose the rescue entry, run `sudo bluevm-host rollback --last` there and restart. Otherwise check:
   - the desktop runs on the iGPU;
   - `lspci -nnk -s 01:00` shows `vfio-pci` for `.0` and `.1`;
   - there is no `drm/` directory for `01:00.0`;
   - `/dev/dri` holds only the iGPU nodes;
   - iGPU HDMI audio and onboard audio are present (`pactl list cards short`).
4. `bluevm-host check` reports `gpu-binding` OK, with the INFO that names the fallback (the rescue entry, or the kernel the plan named) and no warning for the fallback image.
5. **H-9 gate.** At the GRUB menu, add `module_blacklist=vfio_pci` to the default entry once. Record what binds the RTX and whether the desktop comes up. Also boot the rescue entry and the fallback kernel the plan named, if any, and record the RTX driver for each. For each of these boots, also record the `BOOT_IMAGE=` value on `/proc/cmdline` and what `sudo bluevm-host check` reports for `gpu-binding`: the cause it names in its ERROR "Early binding did not take effect" (R4-S-01), or "vfio-pci, no ERROR" when the RTX is on vfio-pci at that boot (R5-S-10). After these boots, run `sudo grubby --default-index` again: it must name the entry step A.4 recorded. If it does not, record that under H-4, make the recorded entry the default again with `sudo grubby --set-default=/boot/vmlinuz-<kernel recorded in A.4>`, check it with `sudo grubby --default-index`, and go on only when `sudo bluevm-host check` no longer gives the `gpu-binding` WARNING "After a normal restart ... stays with its host driver" (R6-H-08). Only a tested escape goes into docs/BLUEVM-HOST.md and the post-apply notes. The GUI offers setup-vfio only after this is recorded (DV-19). Restart normally before step 6.
6. Run `sudo bluevm-host rollback --last` and reboot. nouveau is back, `/boot` holds no `initramfs-*.img.tmp`, and `bluevm-host check` reports the `gpu-binding` ERROR with the `setup-vfio` action. Then apply setup-vfio again and restart.
7. After `sudo dnf upgrade 'kernel*'`, the new image contains the config (H-13). If dnf finds no newer kernel, postpone this step; no later step needs it. Then roll back the newest `applied` setup-vfio record with its TXID from `sudo bluevm-host history` (`sudo bluevm-host rollback <TXID>`; `--last` would pick a newer hook record when this step was postponed; when it is done after part E, step 8 there counts its two updates from the setup-vfio that is applied again here): the new kernel is rebuilt without the config. Apply again and restart, then confirm as in step 3 that `lspci -nnk -s 01:00` shows `vfio-pci` for `.0` and `.1`, and that `bluevm-host check` reports `gpu-binding` OK (R4-S-04).

**D. install-hooks** (H-6, H-12, H-24)

**The VM of parts D to F** is one blueVM VM, made with the wizard before this part and not started before the gate below holds. The wizard needs the Windows 11 ISO and the virtio-win ISO, so download both first. Its disk is an image file on Fedora's SSD, and it uses the balanced profile (16 GiB), so that the desktop and the session that guides this checklist can stay open: a start with the default profile (24 GiB) needs about 26.6 GiB of MemAvailable. While Windows is not installed in it, end each run with `virsh -c qemu:///system destroy <name>`, a forced power-off that deletes nothing. Repeat part F steps 2 and 4 once Windows and its NVIDIA driver are installed, because only a running driver shows whether the card survives a stop.

**Gate before any VM start** (O-W17, R4-S-04, R5-S-02). `virsh -c qemu:///system dumpxml <name>` shows `managed='no'` on every GPU hostdev of that VM (wizard slice W0), and `01:00.0` and `01:00.1` are its only PCI hostdevs. `virsh -c qemu:///system domblklist <name> --details` shows only the type `file` and no source under `/dev/`: the hook does not protect the 512 GB SSD, and `virsh start` skips the wizard's disk check. `lspci -nnk -s 01:00` shows `vfio-pci` for `.0` and `.1`, and, once step 1 below has installed the hook, `sudo bluevm-host check` reports `hook` OK. If any of them fails, stop and run no step of parts D, E and F until all hold: libvirt refuses to start a `managed='no'` VM while the card is not on vfio-pci, and these parts test the current profile with the hook, not a VM whose GPU hostdevs say `managed='yes'`, with which libvirt can take the card from its host driver whenever early binding is not active (section 8 item 2, R5-tests-F-05; only two steps start such a copy, on purpose: part F step 4, after this gate, and the option B test of part I). Repeat this gate before the next VM start whenever a step rolls back or removes setup-vfio (after applying setup-vfio again and restarting), after a boot with the escape, the rescue entry or the fallback kernel (part F step 3), after a stop that left a host driver on the card (part F step 4) and after `remove-hooks` (once `install-hooks` has run again, part E step 6) (R5-S-03); the refused starts of part F step 3 and the option B test of part I are the only starts planned without it.

1. Run `sudo bluevm-host install-hooks`.
   - `ls -lZ /etc/libvirt/hooks/qemu.d/` shows only `bluevm`, with `virt_hook_t` and mode 0755.
   - `ls -Zd /run/bluevm /run/bluevm/hugepages` shows the tmpfiles labels and modes.
   - Record `systemctl status virtqemud`.
2. `sudo /etc/libvirt/hooks/qemu.d/bluevm --self-test` prints the inventory summary: the BDF of the NVMe SSD that Fedora runs from under `storage_pci`, the USB controller of the keyboard under `input_pci`, and a keyboard count of at least 1.
3. Start the VM. While it runs, check:
   - `grep -i huge /proc/meminfo`;
   - `sudo cat /run/bluevm/hugepages/*.json` (no VM name inside, mode 0600);
   - `journalctl -t bluevm-hook`.
   Stop the VM: the pool returns to its earlier size.
4. Record whether the reload alone made libvirt run the hook (H-12).
5. Run `sudo ausearch -m avc -ts boot` and record any denials involving `virt_hook_t`, `/run/bluevm` or `/sys/kernel/mm/hugepages`.
6. A VM that is not a blueVM VM. Make a drill copy (recipe in part E) of 2 GiB named `bluevm-drill-plain`, and also remove `<metadata>` and `<memoryBacking>` from it. Start it with `virsh -c qemu:///system create plain.xml` and end it with `virsh -c qemu:///system destroy bluevm-drill-plain`: no ledger and no hook log lines appear. (A GNOME Boxes VM would prove nothing: it runs in the session instance, where libvirt never calls this hook.) A VM with the RTX as a `managed='yes'` hostdev is never started here; only part F step 4, and the option B test of part I, start such a copy (R6-H-09, R7-H-04).
7. `sudo bluevm-host check` reports `hook`, `selinux-hooks` and `domain-guard` OK (without root, `hook` says "needs root" when `/etc/libvirt` cannot be read, H-5).

**E. Failure drills** (H-11, H-15, H-23)

**Drill copies.** Steps 3 and 7 use copies of a VM's XML that cannot touch its files or any device. Save `virsh -c qemu:///system dumpxml <name>` to a file, and in that copy:
- write a new `<name>` that starts with `bluevm-drill-` and a new `<uuid>` (from `uuidgen`); keep `<metadata>` and `<memoryBacking>`, because without the blueVM marker the hook ignores the domain and exits 0;
- set `<memory>` and `<currentMemory>` to the size the step names;
- in `<os>`, remove the `firmware` attribute and the `<firmware>`, `<loader>` and `<nvram>` elements. An `<nvram>` path left in the copy is the original VM's file: libvirt then refuses a plain undefine, and `--nvram`, or Delete in virt-manager, would delete that VM's firmware variables;
- remove every `<disk>`, `<hostdev>`, `<interface>`, `<filesystem>`, `<shmem>` and `<tpm>` element.

`grep -nE '<(disk|hostdev|interface|filesystem|shmem|tpm|loader|nvram|firmware)\b|firmware=' <copy>` must print nothing, `grep -E '<(name|uuid)>' <copy>` must show the new name and the new UUID (with the old ones, `define` would replace the original VM's definition), and `virt-xml-validate <copy> domain` must pass.

Steps:
1. Low memory: open applications until MemAvailable is below the need plus 2 GiB. The start is refused with the low-memory message in virt-manager, and `HugePages_Total` does not change. Record PSI and oomd events during the drill.
2. After long uptime, with other programs closed, measure the time and success rate of `sudo bluevm-host hugepages alloc --profile default` (12288 pages), and run `sudo bluevm-host hugepages free` after each try.
3. Two starts at the same time. Make two drill copies of 4 GiB, `bluevm-drill-a` and `bluevm-drill-b`; they have no disk and only reach the firmware screen. Start both as transient domains: `sudo sh -c 'virsh -c qemu:///system create a.xml & virsh -c qemu:///system create b.xml & wait'`. Both run, `sudo ls /run/bluevm/hugepages` shows one ledger each, and `HugePages_Total` is back at its earlier size after `virsh -c qemu:///system destroy` of both. Two real profiles cannot run together here: they need 32 to 48 GiB, and there is one RTX.
4. Run `sudo systemctl restart virtqemud` while a VM runs. The VM keeps running, and stopping it later frees the pages.
5. Signals during `sudo bluevm-host setup-vfio`. setup-vfio is applied at this point, so first run `sudo bluevm-host remove-vfio` without a restart, so that each run below has images to rebuild; after the drills, apply setup-vfio again, restart and repeat the gate of part D (R4-S-04):
   - Ctrl-C during dracut: dracut finishes the current kernel (it runs in its own session), then the change is restored; exit 6, and `history` shows `failed-restored`.
   - Closing the terminal: the same result.
   - `sudo kill -9 <helper pid>`, where the helper is the Python process that `pgrep -af 'bluevm-host setup-vfio'` lists, not the `sudo` one. The orphaned dracut keeps the setup lock. Until it ends, a second `setup-vfio` is refused with exit 8, because its plan already finds dracut busy and the record open, and `sudo bluevm-host rollback --last` exits 11 after 30 seconds; record the codes you see. If this rollback exits 0 instead, dracut ended in time and the record is restored: check that no `.tmp` image is left, and skip the rest. Afterwards `setup-vfio` is still refused (exit 8, open record), and `sudo bluevm-host rollback --last` restores and leaves no `.tmp` image.
6. Run `sudo bluevm-host remove-hooks` while a VM runs. Check the warning, then run `sudo bluevm-host hugepages free --stale` after the VM stops. Then run `sudo bluevm-host install-hooks` again and confirm that `sudo bluevm-host check` reports `hook` OK and `selinux-hooks` as in part D step 7. Step 7 of this part runs the installed hook, and part F needs it (R5-S-02, R6-H-11).
7. **Guard drills, without starting a VM.** Never start a domain that holds host storage or the host keyboard.
   - Make a drill copy of 2 GiB named `bluevm-drill-do-not-start`.
   - Find Fedora's SSD at this boot, from its mounted EFI partition:
     ```
     ESP=$(findmnt -no SOURCE -t vfat /boot/efi); DISK=$(lsblk -no PKNAME "$ESP")
     lsblk -dno NAME,SIZE,MODEL "/dev/$DISK"      # must be the 119 GB SSD; if it is not, stop
     readlink -f "/sys/class/block/$DISK"         # PCI address: the last 0000:xx:yy.z, right before /nvme/
     find /dev/disk/by-id -lname "*/$DISK"        # paths of the whole SSD
     find /dev/disk/by-id -lname "*/${ESP##*/}"   # paths of its EFI partition
     ```
   - For each device below, write `test.xml` anew from the drill copy with only that device added, and run the installed hook directly: `sudo /etc/libvirt/hooks/qemu.d/bluevm bluevm-drill-do-not-start prepare begin - < test.xml; echo $?`. If a device that must be refused gives exit 0, run the `release end` command below and stop: either the XML names the wrong device, or the guard is broken.
   - The PCI address found above as a PCI hostdev with `managed='no'` gives `host-storage`, exit 1.
   - `check` runs the same guard on defined domains. Define only this variant, now, before any variant with a disk is written: `grep -c '<disk' test.xml` prints 0 and `grep '<name>' test.xml` shows `bluevm-drill-do-not-start`. Then run `virsh -c qemu:///system define test.xml`, check that `sudo bluevm-host check` reports `domain-guard` ERROR for it, and run `virsh -c qemu:///system undefine bluevm-drill-do-not-start`. Do not start it in between; an accidental start does nothing, because libvirt refuses an unmanaged PCI hostdev that a host driver holds [F: 3.1], whichever of libvirt and the hook acts first (section 7.7, R4-S-02).
   - A `<disk type='nvme' device='disk'>` whose `<source type='pci' managed='no' namespace='1'>` holds that address gives `host-storage`, exit 1 (S-NF-01). Never define it: for an unmanaged `nvme` source the facts do not establish which step stops a start (section 4.2 check #7, H-10; R6-H-04).
   - The whole SSD and its EFI partition, each as `<disk type='block'>` with a path from above, give `host-storage`, exit 1. **Run these two only through the hook; never define them.** `managed='no'` protects a PCI device, not a block disk: once such a domain is defined, only the hook stands between an accidental start and Fedora's data. Every partition of Fedora's SSD is mounted, so the case "another partition of the host's disk" stays covered by the fake-host tests; do not use the 512 GB SSD for it.
   - The USB keyboard as a hostdev gives `host-input`, exit 1. If a Bluetooth keyboard is used, the Bluetooth adapter as a USB hostdev gives `host-input`, exit 1 (S-NF-02). So does a mouse or a wireless receiver that also has a keyboard interface, by design.
   - A USB device without a keyboard interface, for example a plain mouse, is allowed, exit 0. Then run `sudo /etc/libvirt/hooks/qemu.d/bluevm bluevm-drill-do-not-start release end - < test.xml` so that the pages are returned.
   - Delete the test files (they hold the SSD's serial number), and go on only when `virsh -c qemu:///system list --all` shows no `bluevm-drill-` domain.
8. After two kernel updates have happened naturally (this can take weeks; go on with parts F, G and H meanwhile), roll back the setup-vfio applied at the end of step 5, created before the two updates: `sudo bluevm-host history` lists it as the newest `applied` setup-vfio record, and `sudo bluevm-host rollback <TXID>` with its TXID exits 0 and lists the removed kernels as skipped (SEC-09). Name the TXID: `rollback --last` would pick the `install-hooks` record of step 6; an older applied setup-vfio record (from part C) is refused with exit 8 `later-transaction`, because the records of step 5 share its change ids; and the records already rolled back in part C print "Nothing to do" (exit 0) (R5-tests-F-02). Then apply setup-vfio again, restart and repeat the gate of part D (R4-S-04).

**F. Cycles** (H-10)
1. Repeat the gate at the start of part D: `managed='no'` on every GPU hostdev of the blueVM VM (wizard slice W0, O-W17), the RTX on `vfio-pci`, and `sudo bluevm-host check` reporting `hook` OK (R5-S-02).
2. 20 start/stop cycles with early binding. There is no host freeze, `journalctl -k` shows no vfio errors, and the RTX stays on `vfio-pci` after each stop.
3. A refused start. At the GRUB menu, add `module_blacklist=vfio_pci` to the default entry once (the escape tested in C.5), and record the RTX driver with `lspci -nnk -s 01:00` and whether `/sys/bus/pci/devices/0000:01:00.0/drm` exists. Record `ls -lZ /etc/libvirt/hooks/qemu.d/bluevm` and that `sudo bluevm-host check` reports `hook` OK; a start without the installed hook leaves no prepare line and is no evidence of the order, so it is not recorded for H-10 (R5-S-02). With the hook installed, start the blueVM VM once from virt-manager and once with `virsh -c qemu:///system start <name>`. Each start is refused: no VM runs, `lspci -nnk -s 01:00` shows the same driver, the desktop keeps running and `HugePages_Total` is back at its earlier size. For each start, record the message it reports, libvirt's "Unmanaged PCI device ... must be manually detached from the host" or the guard's `gpu-in-use-by-host`. Only record it: do not do what libvirt's message asks, that is, do not run `virsh nodedev-detach` (R7-H-03, see the top of this section); a normal restart puts the card back on vfio-pci. Also record the `journalctl -t bluevm-hook` lines each start left: a prepare line means that the hook ran before libvirt's hostdev check. The message alone shows that order only when a GPU driver and its DRM nodes held `.0` at that boot (R4-tests-NF-02). If the message is the guard's, boot once more with `module_blacklist=vfio_pci,<driver>`, where `<driver>` is the GPU driver lspci reported (nouveau, or nova_core if that bound the card), check with lspci that no GPU driver holds the RTX, so that the guard lets the start reach libvirt, and record libvirt's message (R4-S-04). Restart normally afterwards.
4. A VM defined before wizard slice W0 (section 8 item 2; R4-tests-NF-01). First repeat the gate of part D (`lspci -nnk -s 01:00` shows `vfio-pci` for `.0` and `.1`) and confirm that `sudo bluevm-host check` reports `gpu-binding` OK; if either fails, stop here, because with this copy libvirt can take the card from its host driver (R5-S-03). With early binding active, save the VM's XML (`virsh -c qemu:///system dumpxml <name> > m.xml`), set `managed='yes'` on its GPU hostdevs in `m.xml`, and start it as a transient domain with `virsh -c qemu:///system create m.xml`; the persistent definition keeps `managed='no'`. Shut the guest down, or `destroy` it while Windows is not installed, and record `lspci -nnk -s 01:00`: the source reading of section 8 item 2 expects `vfio-pci` for `.0` and `.1`. If a host driver holds the card instead, such a VM gives the card back at every stop; record it for a design revision, then restart and repeat the gate of part D before any later VM start (R5-S-03).

**G. pkexec and the GUI** (H-14)
- With the installed RPM, `pkexec bluevm-host check` asks for the administrator password and shows the blueVM message.
- From the checkout, the GUI refuses privileged actions unless `BLUEVM_DEV_PKEXEC=1` is set; with it set, the generic prompt appears.
- Cancelling the prompt shows "cancelled" in the GUI. Every change asks for the password again.
- The steps in the GUI need slice S10; without it, run only the first one.

**H. Protections at the end** (H-16)
- SELinux is still enforcing and Secure Boot is still on.
- `getsebool -a` and `semanage permissive -l` are unchanged against the files saved in A.1.
- `/proc/cmdline` has no `amd_iommu=on`.
- There are no new AVC denials for enforcing domains.
- If part I is run, repeat this part after it.

**I. Option B, for information only; skipped by default** (H-19). Nothing in blueVM depends on the result.

**Here libvirt takes the RTX from nouveau while the desktop runs. That can freeze the desktop or crash the kernel, when the VM starts and again when it stops [F: 3.3].** Run it only when the owner asks for it after reading this. Before it, save your work, close all programs, unplug any monitor cable from the RTX and have the second way in ready; if nothing responds, only the reset button helps. Part E step 8 is done, because this part rolls back the record that step needs, and `virsh -c qemu:///system list --all` shows no `bluevm-drill-` domain, because this part removes the hook.

Find the newest `applied` setup-vfio record in `sudo bluevm-host history`, as part E step 8 does, run `sudo bluevm-host rollback <TXID>` with its TXID (not `--last`, which picks the newest applied record of any operation), and restart, so that nouveau binds the RTX. Check that with `lspci -nnk -s 01:00`: function `.0` shows `Kernel driver in use: nouveau`; if it does not, the test would not be the one described (R7-H-05): skip it and go straight to "Afterwards". Then run `sudo bluevm-host hugepages alloc --profile balanced` (the profile of this VM) and `sudo bluevm-host remove-hooks`. Save the VM's XML (`virsh -c qemu:///system dumpxml <name> > b.xml`) and set `managed='yes'` on its GPU hostdevs in `b.xml` (with the profile's `managed='no'` libvirt refuses the start instead of detaching the card, O-W17). Start it as a transient domain with `virsh -c qemu:///system create b.xml` while nouveau is bound; the persistent definition keeps `managed='no'`, so a later start, also after a host freeze and a reset, cannot repeat the detach (R4-S-05). Record GNOME's behaviour at the start and at the stop, then run `sudo bluevm-host hugepages free`.

Afterwards, in every case: apply setup-vfio again, restart, run `sudo bluevm-host install-hooks`, and repeat the gate of part D and part H. This is not a supported mode.

**J. Tool transcripts** (H-20, for S13). Save the raw output of these commands into one directory:
- `sudo grubby --info=ALL` and `sudo grubby --default-index`;
- `sudo lsinitrd <image>` and `sudo lsinitrd -f /etc/modprobe.d/bluevm-vfio.conf <image>`;
- `sudo restorecon -n -v` on the managed paths;
- `systemctl show -p ActiveState,ExecReload virtqemud.service`;
- `rpm -q --qf '%{VERSION}\n' libvirt-daemon`;
- `modprobe -R` for the two RTX modaliases.
Redact the machine-id, filesystem UUIDs and the hostname before anything goes into the repository.

---

## 15. Deviations from the ROADMAP text

1. **DV-1: new commands `setup-vfio` and `remove-vfio`.** On the reference host nouveau binds the GPU. ROADMAP "Fase 6" and the ARSITEKTUR risk row ask for early binding, or for keeping GNOME off the card, from the first passthrough test. A command is needed so that the host becomes ready without manual file edits. With the profile's `managed='no'` (O-W17), early binding is also a precondition of every start of a blueVM VM (section 8).
2. **DV-2: extra commands.** `remove-hooks`, `rollback` (with `--abandon`), `history`, `hugepages status` and `hugepages free --stale` exist because "every action offers rollback", the emergency exits and the GUI need them.
3. **DV-3: the hook source is `virtinst/bluevm/qemuhook.py`**, not a file under `data/bluevm/`. One source serves the hook, the hugepages commands and the tests; `install-hooks` copies it from the installed package. `data/bluevm/` holds the wrapper template, the polkit policy and the tmpfiles entry.
4. **DV-4: a hook guard** that refuses a blueVM start which would take any of these: the boot display, a GPU still driven by the host, host storage (filesystems, swap, btrfs members, the ESP, partitions of host disks), or the host keyboard. It also checks `interface type='hostdev'`. It enforces the ARSITEKTUR host-device rule and D-01. It is a safety net, not a security boundary. For a managed PCI device its refusal comes before libvirt's own detach only if the hook runs first, which H-10 records (section 7.7, R4-S-02).
5. **DV-5: the start flow changes.** With early binding and the profile's `managed='no'` (O-W17, wizard slice W0), ARSITEKTUR "Alur saat VM dinyalakan" step 4 (libvirt swaps the driver) and step 7 (the GPU returns to the host driver) no longer happen, and its component row on libvirt moving the GPU to vfio-pci (`managed='yes'`) and its "Konfigurasi VM target" sample, which shows `managed='yes'`, change too; the wizard design records the same change (its section 8). Whichever of S11 and wizard slice W6 merges first makes these ARSITEKTUR edits; the other only checks them (R4-S-07, R4-tests-NF-11). libvirt refuses to start the VM while a function is not on vfio-pci, so early binding is a precondition of every start (section 8). The GPU stays on vfio-pci until `remove-vfio` and a restart. Phase 6 brings switching back and revisits `managed` in a versioned profile change.
6. **DV-6: the hook frees only the persistent pages it added for that VM**, through write-ahead ledger states, and leaves manual and boot-time reservations alone. It also handles `started begin`, for bookkeeping only.
7. **DV-7: `setup-iommu` adds nothing on AMD**, and `iommu=pt` needs the explicit `--iommu-pt`.
8. **DV-8: the polkit policy is English-only.** xgettext has no polkit ITS rules here, so a translated policy would fail `test_validate_pot_strings` (O-10).
9. **DV-9: "aturan polkit" is a `.policy` actions file** with `auth_admin` for every action, including the read-only ones run through pkexec. There is no JavaScript `.rules` file.
10. **DV-10: unsupported boot setups are refused**: ostree/Atomic, sdubby/systemd-boot, UKI, `$kernelopts` entries and non-BLS GRUB (O-3).
11. **DV-11: the guaranteed 1 GiB mode is only partial.** The hook and `hugepages alloc --page-size 1G` handle 1G pools when a mount exists. There is no boot-time reservation, no kernel parameter and no profile change (O-14).
12. **DV-12: no automated package install, libvirt group membership or nested-virtualization setup.** `check` prints the exact commands (O-7, O-15). This is still not a manual file edit.
13. **DV-13: no `--connect`.** `check` and `hugepages free --stale` always use `qemu:///system`, so the root process never takes a caller-chosen URI (SEC-01).
14. **DV-14: `tests/bluevm_fakes.py`** is a helper module in `tests/` with an imported autouse fixture, and `tests/bluevm_propcheck.py` is the gate's pytest plugin (section 12.6); ARSITEKTUR lists only `tests/test_bluevm_*.py` and data files. `tests/conftest.py` is not changed.
15. **DV-15: the GUI dialog is optional (S10).** The Phase 4 deliverable is the CLI, polkit, the hook and `hostclient`; the Phase 3 wizard uses `hostclient`.
16. **DV-16: `hugepages alloc` and `free` change only runtime state**, recorded in ledgers under `/run`, not as transactions under `/var/lib/bluevm`. Their rollback is `hugepages free` or a restart.
17. **DV-17: not "registered in meson like virt-install".** The installed entry point is a blueVM-owned privileged wrapper (`data/bluevm/bluevm-host.in`, `#!<python3> -IB`, isolated prologue), installed by `configure_file`, plus a tmpfiles.d entry. Upstream's `make_bin_wrapper` (`#!/usr/bin/env python3`, imports before any hygiene) is not safe for a pkexec target (SEC-02).
18. **DV-18: `setup-iommu` restores by meaning, not bytes.** Rollback uses the inverse grubby call and compares argument multisets, and the rescue entry keeps the old arguments. Argument order may differ after a rollback: grubby appends a re-added token at the end of the line. The S4 tests therefore require a byte-equal tree only where every re-added token (replaced or removed) is already last, in the order of the inverse `--args`, and compare argument lines as token multisets otherwise (section 12.3, R3-tests-NF-A, R4-S-09).
19. **DV-19: the GUI does not offer `setup-vfio` until H-9** (a tested escape for an early-binding boot problem) is recorded in PROGRESS. The CLI offers it with the SSH and monitor advice. Until then Host Check shows the `gpu-binding` ERROR without a Fix button, and the user runs `sudo bluevm-host setup-vfio` in a terminal; with `managed='no'` (O-W17) no blueVM VM that uses the GPU starts before that (R4-tests-NF-10).
20. **DV-20: `rollback --abandon`** closes a record that cannot be rolled back, after showing the manual steps.
21. **DV-21: the guard refuses passthrough of a host keyboard and of host-disk partitions** until Phase 5 designs input passthrough (O-20) and the owner decides on an opt-in for disk passthrough (O-19).

---

## 16. Needs real hardware (owner's Fedora 45 host)

On 22 Dec 2026 the platform facts and the simulators were compared with the real Fedora 45 tools, in containers and small VMs, and with the files of this PC that a normal user can read (section 9 of the platform facts). Each item now says what that answers and what still needs this PC. Nothing here counts as verified on hardware: an item closes only when its step of the checklist (section 14) has run on this PC.

1. **H-1:** whether the IVRS table appears with the ASRock B550 Pro4 BIOS IOMMU set to "Auto", or only with "Enabled". Found on 22 Dec 2026 (BIOS P4.00): no IVRS table and no IOMMU groups with the setting the board had, both present after the owner chose "Enabled". The earlier value was not recorded. **Still open:** only what "Auto" gives; nothing waits for it, because "Enabled" works [F: 1.8].
2. **H-2:** the IOMMU group of the RTX slot (expected READY) and the default domain type of the groups on F45. Found on 22 Dec 2026: group 0 holds `01:00.0` and `01:00.1` with the dummy host bridge `00:01.0` and the PCIe bridge `00:01.1` only, which is READY. The domain types, read as a normal user with no IOMMU argument on the kernel command line: `DMA-FQ` for groups 0, 1, 3 and 4, and `identity` for group 2, the iGPU's, which the AMD driver most likely chooses by itself [F: 1.4]. One `identity` group is therefore no sign of `iommu=pt`. **Still needs this PC:** only the record of A.1 and A.11.
3. **H-3:** whether nouveau and simpledrm are in the F45 initramfs, and the plymouth `UseSimpledrm` setting. **Answered for an image that was built in a container for this PC's devices:** nouveau is in it, simpledrm is built into the kernel, and Fedora 45 does not set `UseSimpledrm` [F: 3.6]. **Still needs this PC:** the images in `/boot`, which only root can read (A.3).
4. **H-4:** that `/usr/bin/grubby` belongs to the grubby package (not sdubby); whether `/etc/kernel/cmdline` exists after a clean install; the permissions of `/boot/loader/entries` and of `/boot/efi` (vfat, root-only, as `ROOT_ONLY_PATHS` assumes; T-NF-02); the rescue entry, its kernel version and whether its modules still exist; grubby's behaviour on F45 (first-match removal, also that a `key=value` which `--remove-args` names twice is removed twice, as the advice of section 6.1 needs, and seeding); and how an administrator makes another entry the default boot entry, which the `fallback-default` advice and check #5 describe without naming a command (R5-S-04); the `GRUB_DEFAULT` and `GRUB_SAVEDEFAULT` settings, and whether booting the rescue entry or the fallback kernel once changes `grubby --default-index` (part C step 5; R6-H-08); and whether `grubby --default-index` can fail as root, which `default-entry-unknown` refuses (R6-H-02). **Read on this PC:** the owner is the grubby package; `/etc/kernel/cmdline` exists (0644); `/boot/loader/entries` and `/boot/efi` are 0700, the latter through `fmask=0077,dmask=0077`; `GRUB_DEFAULT=saved`, and no `GRUB_SAVEDEFAULT` line. **Shown in a container or a VM:** removal takes the first match, and a token that is named twice goes twice, in all entries and both files; but a missing `/etc/kernel/cmdline` is seeded from the LAST entry, not the newest [F: 2.1, 2.2]; `sudo grubby --set-default=/boot/vmlinuz-<version>` makes another entry the default; with these GRUB settings one boot of the rescue entry or of another kernel does not change `--default-index`; and as root neither `--default-index` nor `--info=ALL` fails: with a stored default that names no entry the first prints an empty line, and without any entry file the second prints nothing, both with exit 0 [F: 2.5, 9.4]. **Still needs this PC (A.4, C.5):** its real entries and grubenv, a unified kernel image if there is one, the rescue entry with its kernel version and modules, and the SELinux labels of the boot files after a grubby call.
5. **H-5:** the permissions of `/etc/libvirt` and `/etc/libvirt/hooks`, which decide what an unprivileged `check` can show. **Read on this PC:** `/etc/libvirt` is 0700 root:root, as Fedora's package ships it, so a normal user cannot see whether `hooks/` exists, and check #8 can only say "needs root" [F: 4.9]. **Still needs this PC:** `hooks/` itself, as root (A.5, D.1).
6. **H-6:** the hook gets `virt_hook_t` and is executed by `virtqemud_t`. Record whether `virtqemud_t` is permissive in the installed policy and which AVCs the hook's sysfs and `/run` writes cause. Check with `sesearch` whether an allow rule exists. **Shown in an F45 VM with the policy package of this PC:** the label is right, `virtqemud_t` is permissive, and no rule allows `execute` or `execute_no_trans`, so the hook runs only because the domain is permissive. Logged are the start of the hook itself, a write to `compact_memory`, and changes to files in `/run/bluevm` that root created first; the pool writes in sysfs are allowed and leave no record [F: 4.10, 9.24]. The enforcing test was done there too: every VM start fails, and a restart of virtqemud ends running VMs [F: 9.25]. Such a test only ever happens on a disposable F45 VM, never on the owner's host, and `semanage permissive -d virtqemud_t` does not work for it; [F: 9.25] has the way that does. **Still needs this PC:** the label and the AVC list after the first real starts (A.6, D.5).
7. **H-7:** whether the libvirt stack is installed on a clean F45 Workstation, and the state of the virtqemud sockets. Found on 22 Dec 2026, before the packages of the blueVM guide were installed: `gnome-boxes`, `libvirt-daemon-kvm` and `libvirt-daemon-config-network` 12.6.0, `qemu-kvm` 11.1.2, `edk2-ovmf` and `swtpm` were there, `virt-manager` was not, and `virtqemud.socket` was enabled and active. `virtqemud.service` is enabled too and, by its unit file, ends after 120 s without work, so "inactive" next to an active socket is normal [F: 8.2]. **Still needs this PC:** only the record of A.5.
8. **H-8:** early binding after a reboot: `.0` and `.1` on vfio-pci, no DRM nodes, iGPU display and audio intact, and the exact `rd.driver.pre` value. **Shown in a VM with emulated stand-ins for the card:** both functions are on vfio-pci before udev starts and stay there, without a DRM node, and the value is `rd.driver.pre=vfio_pci`, with an underscore [F: 3.2, 9.9]. **Still needs this PC (C.2 to C.4):** the RTX itself, with nouveau in the image, and the picture and sound of the iGPU.
9. **H-9 (gate for the GUI):** a GRUB-time escape for early binding (candidate `module_blacklist=vfio_pci`), plus what the rescue entry and the fallback kernel bind, the `BOOT_IMAGE=` value on `/proc/cmdline` at each of these boots (check #5 matches the file name after its last `/`; R5-S-10), and the `gpu-binding` result that `check` gives there (part C step 5). **Shown in VMs:** the escape works in exactly this spelling; with a dash, or as `modprobe.blacklist=` or `rd.driver.blacklist=`, it does nothing [F: 9.10]. An IOMMU that is off, and other ids for vfio-pci on the kernel command line or in another file of `/etc/modprobe.d`, leave the host drivers bound too, so check #5 has to look for these causes as well [F: 9.10, 9.36]. Ids of an older guide are more than a cause for check #5: once setup-vfio loads vfio-pci early they can take a drive that the host starts from, so setup-vfio has to refuse them; in a VM the escape brought such a system back [F: 9.36]. A boot of an image without the configuration is decided for each function: `.0` stays on its host driver, `.1` goes to vfio-pci [F: 9.13]. With the real GRUB `BOOT_IMAGE=` ends in `/vmlinuz-<version>` or `/vmlinuz-0-rescue-<machine-id>`, so the match after the last `/` holds [F: 9.8]. **Still needs this PC:** all of C.5. The gate stays closed until then.
10. **H-10:** with the profile's `managed='no'` (O-W17) libvirt never moves the RTX: it stays on vfio-pci after every stop, and 20 start/stop cycles succeed. A start while the RTX is not on vfio-pci is refused without a detach or a host freeze. The test driver starts such a VM, so only real libvirt shows the refusal (part F). **Shown with real libvirt 12.6.0 in a container:** the prepare hook runs before libvirt checks or touches a PCI device, so a refusal of the guard comes first and its text is what the user sees; when the hook lets the start pass, libvirt answers "Unmanaged PCI device ... must be manually detached from the host" and the driver stays [F: 9.19]. This order was the gate for what the design says about the guard and managed PCI devices, so those claims stand (section 7.7, R4-S-02), for VMs that start with the hook installed; attaching a device to a running VM calls no hook. An `nvme` disk is the exception: libvirt 12.6.0 ignores `managed='no'` there and takes the controller from its host driver at every start [F: 9.20], so only the guard protects it, and check #7 must not treat that `managed='no'` as safe (section 4.2 check #7; R5-S-06, R6-H-04). This was shown with a made-up PCI tree and is never tried on this host: its only NVMe controller without host storage is that of the SSD that may hold the owner's Windows data, which shares IOMMU group 1 with Fedora's SSD and never goes into a test domain, and part E step 7 never starts such a domain. **Still needs this PC (part F):** the 20 cycles with the RTX. A refused start, with its message and its `journalctl -t bluevm-hook` lines: expect the guard's `gpu-in-use-by-host` when a GPU driver and its DRM nodes hold `.0` at that boot, and libvirt's text otherwise (section 8, R4-tests-NF-02); libvirt's text reaches only the client, not the journal. Only starts made with the hook installed (`hook` OK right before them, part F step 3) count (R5-S-02). And the RTX driver after a transient copy with `managed='yes'` has run and stopped under early binding, expected `vfio-pci` (section 8 item 2, part F step 4; R4-tests-NF-01).
11. **H-11:** time and reliability of allocating 12288 × 2 MiB pages after long uptime; how much compaction helps; MemAvailable, PSI, zram and oomd events on the desktop against the 4 GiB, 2 GiB and 512 MiB defaults (O-4). **Shown in small VMs with the Fedora kernel:** the pool counts as designed, a partial allocation reports success, and the code of slice S6 left the right pools in every case [F: 5.2, 5.3, 9.26]. One compaction and one retry is enough, because further rounds add almost nothing, but its help varies from none to eightfold [F: 5.4]. systemd-oomd acts at 80% memory pressure for 20 s and does not watch the VMs [F: 5.8]. **Still needs this PC (A.7, part E steps 1 and 2):** 12288 pages on the desktop in daily use, with the time, the success rate and the PSI, zram and oomd events.
12. **H-12:** whether `systemctl try-reload-or-restart virtqemud` (SIGHUP) makes libvirt find the new hook, or a restart is needed. **Shown in an F45 VM:** the reload is enough, provided that the drivers of the daemon are up and no VM is just starting [F: 4.8, 9.21]; removing a hook needs neither a reload nor a restart [F: 9.22]. **Still needs this PC:** D.4, with "the reload alone" as the expected answer.
13. **H-13:** a kernel installed after setup inherits the vfio config in its initramfs and the setup-iommu arguments. **Shown in a VM for the arguments:** a new kernel takes them from `/etc/kernel/cmdline` [F: 2.3]. **Shown in a container for the initramfs:** the image that kernel-install makes after setup-vfio holds the configuration; no start from such an image was tried [F: 9.13]. **Still needs this PC:** C.7.
14. **H-14:** the pkexec prompts with the installed policy, the developer opt-in from the checkout, and the cancel path. **Shown in a container with the real polkitd and pkexec and a test agent:** each action shows its own message, a helper in a checkout gets the generic prompt, a cancelled prompt gives exit 126, and nothing is kept between two calls [F: 6.2, 6.4 to 6.6]. Over SSH pkexec refuses without a prompt [F: 9.30]. **Still needs this PC (part G):** GNOME's own dialog, the opt-in and the steps in the GUI.
15. **H-15:** the failure drills: low memory, concurrent starts, a virtqemud restart while a VM runs, the signals during dracut (Ctrl-C, hangup, `kill -9` with an orphaned dracut), and remove-hooks while a VM runs. **Shown so far in containers and VMs:** the S6 code refuses and restores when memory is short and keeps one ledger for each of two VMs [F: 9.26]; a VM survives a virtqemud restart and its pages come back [F: 9.23]; a dracut that is stopped never damaged the existing image, and an orphaned one keeps the lock until it ends [F: 9.15]; a removed hook is gone at once [F: 9.22]. **Still needs this PC (part E):** every drill with the finished commands.
16. **H-16:** Secure Boot stays on and SELinux stays enforcing throughout, with no changed booleans, no new permissive domains and no new denials with `permissive=0`. Records with `permissive=1` for the start of the hook, and libvirt's own about `disable_ipv6`, are expected [F: 9.24]. **Read on this PC before any change:** SELinux is enforcing, Secure Boot is on and the kernel lockdown is `integrity` [F: 8.3]. **Still needs this PC:** the comparison before and after (A.1, part H).
17. **H-17:** which processes (gnome-shell, kmscon) hold the nouveau nodes before setup-vfio. **Not answered:** kmscon is the text console of this PC [F: 8.4], but only root sees who has the nodes open (A.2).
18. **H-18:** the free space in `/boot` and on the state filesystem for the rebuild and the backups, and the backup size. **Estimate from a container with the GPU firmware packages of this PC:** one image is about 174 MB, takes 21 s and needs up to 379 MiB in `/var/tmp`; `/boot` has 2 GiB, and one kernel is installed [F: 9.18]. **Still needs this PC:** the real sizes, the free space and the time (C.2).
19. **H-19:** for information only, what option B (runtime detach with nouveau bound) does on this host; the test starts the VM from a transient definition with `managed='yes'` on the GPU hostdevs, so the persistent definition never changes (part I, skipped by default; R4-S-05). Not tried anywhere; nothing depends on it.
20. **H-20:** transcripts of grubby, dracut, lsinitrd, restorecon, systemctl, rpm and modprobe on F45, for the S13 replay tests. **Done in containers and VMs:** one file per tool and case, also for virtqemud, pkexec, dnf and PackageKit, kept outside the repository (section 9 of the platform facts). **Still needs this PC:** part J once, to compare its few queries with them.
21. **H-21:** the rpm transaction lock path, and what holding it does to dnf and PackageKit; whether `packagekitd` and `dnf5daemon-server` stay resident while idle, which is why they only add a note (S-NF-07). **Shown in a container, the path and the daemons also read on this PC:** the path is `/usr/lib/sysimage/rpm/.rpm.lock`. Holding it does not make updates wait: only a program on a terminal waits, while dnf5daemon (GNOME Software) and PackageKit fail at once and install nothing [F: 9.31]. dnf5daemon-server stays resident next to GNOME Software, and packagekitd leaves after 300 s [F: 9.32]. **Still needs this PC (A.10):** what GNOME Software shows when its update fails this way.
22. **H-22:** that the logind block inhibitor works for a process started through pkexec and through sudo. **Shown in a container:** it works for both, and root's own `systemctl reboot` is refused while it is held [F: 9.33]. **Still needs this PC:** one look during setup-vfio (C.2), where `systemd-inhibit --list` should show `bluevm-host`, `shutdown:sleep` and `block`; and suspend, which the container could not show.
23. **H-23:** the host inventory on the reference host (btrfs, ESP, zram, USB topology, keyboard detection through `/sys/class/input`, and a Bluetooth keyboard's input path, classic or BLE through uhid, if one is used; S-NF-02) against `lsblk`, `findmnt` and `lsusb -t`. **Not covered by the checks of 22 Dec 2026;** all of it needs this PC (A.9, part E step 7).
24. **H-24:** the result of the selinuxfs access and create queries for `virtqemud_t` → `virt_hook_t` against `sesearch` (`execute`, `execute_no_trans`, and any `type_transition` for class `process`), and its permissive flag (S-NF-06). **Shown in an F45 VM with the policy package of this PC:** both agree: `execute` and `execute_no_trans` are not allowed, there is no transition, and the domain is permissive, so check #9 is a WARNING on Fedora 45 and never OK [F: 9.24]. **Still needs this PC:** the same queries here (A.6, A.11).

**Simulated behaviour and the hardware item that confirms it** (T-15). The third column is the comparison of 22 Dec 2026, with what was corrected since then; "to correct" is work for the simulator in `tests/bluevm_fakes.py`, not for the real tool:

| Simulator assumption | Confirmed by | Compared with the real tool |
|---|---|---|
| FakeGrubby: `--info=ALL` format, first-match removal, `/etc/kernel/cmdline` seeding, the per-entry call leaving both files alone, the permission error without root, a default entry other than the newest, kept in `/.fake/grubby/default` and set by `SysfsBuilder.default_entry()`, a `--default-index` that fails as root (R5-S-04, R6-T-04, R6-H-02), an `--info=ALL` that fails as root, the index -1 for a stored default that names no entry, and `$kernelopts` printed as it is written in the entry (R7-T-03) | H-4, H-20 | Format, first-match removal, the per-entry call and the default entry agree; exit status and output of 1067 random update calls were equal. Corrected since then (F45-8 in section 19.8), so that output and files are equal in all 483 recorded cases: the seed comes from the last entry; an empty `GRUB_CMDLINE_LINUX` stays empty; a default that names no entry prints an empty line, not -1; the entries come in the order of `sort -Vr` over the file names; an argument works as a sed pattern; `$kernelopts` is printed as its value when grubenv sets it; failed writes, and an ALL update without any entry, still exit 0; a normal user gets exit 0 and no output unless the call names a kernel. As root neither real query fails, so those two failures stand for a grubby that cannot start [F: 2.1, 2.2, 2.5, 9.1, 9.2, 9.4]. |
| FakeDracut/FakeLsinitrd: `<image>.tmp` then rename, `lsinitrd -f` output, the `rd.driver.pre` value, the permission error without root | H-3, H-8, H-20 | The rename, the `-f` output and the value (`vfio_pci`) agree. To correct: the `.tmp` is used only when the image exists, so a build that is stopped for a kernel without an image leaves a cut-off image; exit 0 with an incomplete image; exit 1 after the image was replaced; `-f` for a file that is not in the image gives exit 0 and no output; a normal user gets exit 2 with `-f` and 6 for a listing [F: 9.14 to 9.16]. |
| Denying HostFS: the kinds and the `ROOT_ONLY_PATHS` list, `/boot/efi` included | H-4, H-5 | `/boot/loader/entries`, `/boot/efi` and `/etc/libvirt` are root-only on this PC, as the list says. The rest of the list was not compared. |
| FakeVirtqemud: `--version` output | H-7, H-20 | The text agrees; its first word is the path that was called, `/usr/bin/virtqemud`. |
| FakeRestorecon: `-n -v` output format | H-6, H-20 | The line for a wrong label and the silence for a right one agree. To correct: the SELinux user stays as it is, the text for a missing path, and customizable types [F: 9.28]. In every fake host restorecon is now a link to setfiles, as on F45 [F: 9.27]. |
| FakeSystemctl: reload through `ExecReload` | H-12, H-20 | A good reload agrees. Added since then (F45-8 in section 19.8): a reload that fails while the unit stays active, without the wait of 45 s, and the exit codes for a unit that does not exist [F: 9.21, 9.29]. |
| SimKernel: persistent/surplus semantics, compaction effect | H-11 | Persistent, surplus and free pages agree. All 139 differences in 1368 replayed operations come from overcommit, reservations, the memory limit, fragmentation, 1 GiB pages and signals, which it models roughly or not at all [F: 9.26]. |
| `simulate_reboot`: binding from config plus image, rescue and fallback behaviour, and a boot of the stored default entry (R6-T-04) | H-8, H-9 | Early binding, and a boot without the configuration, agree with the VMs. To correct: a fallback or rescue boot is decided for each function; a USB function stays on xhci_hcd; the escape works only as `module_blacklist=vfio_pci`; other ids on the kernel command line or in a later file of `/etc/modprobe.d` win; without IOMMU groups the host drivers bind [F: 9.10 to 9.13, 9.36]. |
| The boot facts that check #5 reads for its causes: `module_blacklist=` and the rescue entry's `BOOT_IMAGE=` on `/proc/cmdline`, with its GRUB device prefix (R5-S-10), and `/proc/sys/kernel/osrelease` of a fallback boot (R4-S-01) | H-9 (checklist C.5) | The `BOOT_IMAGE=` forms with the GRUB device prefix agree with the real GRUB in a VM [F: 9.8]. |
| SysfsBuilder inventory: mountinfo, swaps, btrfs, USB keyboard bits, input devices and Bluetooth adapters | H-23 | Not compared. Its tool files for restorecon and modprobe are links now, as on F45 [F: 9.27]. |
| selinuxfs access and create answers | H-24 | The format agrees. The tests allow everything by default; the real answer allows neither `execute` nor `execute_no_trans` and marks the domain as permissive [F: 9.24]. |
| FakeRpmLock: path and blocking; idle package daemons | H-21 | Path, busy and free agree. It does not show that other programs fail instead of waiting [F: 9.31]. |

---

## 17. Decisions only the owner can make

1. **O-1:** the polkit action prefix `org.bluevm.host.*`, and the metadata namespace `urn:bluevm:libvirt:domain:1.0`. The hook matches on the namespace, so changing it later needs hook format 2. Both are tied to the postponed rebranding.
2. **O-2:** which RPM subpackage carries `bluevm-host`, the policy and the tmpfiles entry (proposed: `virt-manager-common`). Also its `Requires:` (polkit, grubby, dracut, kmod, policycoreutils), and a `%preun` that only warns about the hook, the vfio files and the kernel arguments left behind.
3. **O-3:** whether Phase 4 supports Fedora Atomic/ostree, systemd-boot (sdubby) and UKI. Proposed: refuse them.
4. **O-4:** the memory thresholds. The defaults are `HOST_MIN` 4 GiB (= `plan.HOST_MIN_GIB`), 2 GiB available after the reservation, a 512 MiB QEMU overhead plus the video and shmem sizes, and a warning below `plan.HOST_RECOMMENDED_GIB` (6 GiB). Should they be configurable, for example through a root-owned `/etc/bluevm/host.conf`? Decide after H-11.
5. **O-5:** the polkit defaults. Proposed and specified: `auth_admin` for every action, including `check` and `history` through pkexec; the GUI runs those without pkexec.
6. **O-6:** the guard is on by default; Phase 6 needs an opt-out mechanism.
7. **O-7:** whether bluevm-host automates package installation, libvirt group membership (which is root-equivalent) and enabling `virtqemud.socket` as confirmed commands, or keeps printing the commands.
8. **O-8:** whether to offer `--iommu-pt` at all.
9. **O-9:** backup retention. The default keeps the image backups of the newest applied vfio transaction per kernel and requires max(1 GiB, 5 %) free space after the backups. Is a disk budget under `/var/lib/bluevm` wanted?
10. **O-10:** translating the polkit policy by vendoring the ITS rules (an upstream `po/meson.build` hook), or keeping it English.
11. **O-11:** a man page and bash completion for `bluevm-host`, which need extra hook lines.
12. **O-12:** binding by BDF (driverctl) for hosts with two identical NVIDIA cards, which are refused for now.
13. **O-13:** the language of `docs/BLUEVM-HOST.md`. Proposed: Indonesian, like the other docs. CLI strings are English and translated.
14. **O-14:** in which phase the guaranteed 1 GiB mode arrives: profile `<page size>`, a hugetlbfs 1G mount unit, and boot-time reservation.
15. **O-15:** whether to add a nested-virtualization setup command.
16. **O-16:** if a future policy stops `virtqemud_t` from executing or the hook from writing, whether to ship a minimal, reviewed SELinux policy module. Permissive mode and booleans are never the remedy. Likewise, whether `install-hooks` may ever accept a policy that runs qemu hooks in a separate domain, after a check like H-24 on that policy; until then it refuses with `selinux-hook-unverified` (R1-SEC-NF-01).
17. **O-17:** whether `setup-vfio` may run on a headless host (no connected display outside the GPU slot) with an explicit flag. Right now it refuses.
18. **O-18:** whether the GUI dialog (S10) is part of Phase 4 or goes into the Phase 3 wizard.
19. **O-19:** whether passthrough of a whole disk or partition that shares a controller or disk with the host may be allowed by an explicit, recorded opt-in. Right now the guard refuses it.
20. **O-20:** how Phase 5 designs keyboard and input passthrough: which devices stay on the host, and the recovery path. Until then a host keyboard is refused, a Bluetooth adapter that carries the host keyboard included (S-NF-02).
21. **O-21:** whether privileged runs should move out of the caller's cgroup (`systemd-run --scope` under `system.slice`), so that a frozen or killed user session cannot stop a running restore.

---

## 18. Risks and mitigations

| Risk | Mitigation |
|---|---|
| The hook cannot run (python3 missing or broken, SELinux denies execution), so every VM start on the host fails, and a failing reconnect would kill running VMs | `install-hooks` refuses when the loaded policy denies `virtqemud_t` executing `virt_hook_t` (the caller's file and descriptor permissions of a transition included), or would run the hook in a separate domain it cannot verify (also when that domain's only denials come from permissive domains, R1-SEC-NF-01), or cannot read the policy's decision while SELinux is enforcing or permissive (S-R3-01), and runs a self-test of the installed bytes. `check` reports `selinux-hooks` and strays. `remove-hooks` is an emergency exit, and manual removal is documented. Unhandled operations, including `reconnect`, exit 0 before any work. |
| Early binding leaves the host without a display | Refusals `no-host-display` and `boot-vga`. The iGPU is never touched. Rollback and `remove-vfio` exist. A fallback entry keeps the host driver. Advice: keep SSH and the motherboard output. The GUI waits for the H-9 escape. `check` reports `boot-vga` as an ERROR if the firmware changes the primary display later (SEC-21). |
| A blueVM VM cannot start while the GPU is not on vfio-pci (before setup-vfio, before the restart that applies it or the rollback of remove-vfio, after a boot with the escape, the rescue entry or the fallback kernel, or after remove-vfio or a rollback of setup-vfio and a restart), because its GPU hostdevs use `managed='no'` (O-W17) | libvirt refuses such a start and never takes the card from its host driver, so the host is not at risk. `gpu-binding` reports the ERROR with the `setup-vfio` action without configuration, the ERROR with the `rollback` action while a vfio record is unfinished, the WARNING "Restart to apply" while a restart is pending, also after the rollback of remove-vfio, judged by the record that changed the host last and not by the newest txid (section 5.6, R5-S-01, R6-H-01), and otherwise the ERROR "Early binding did not take effect" with its cause and advice (section 4.2 check #5, R4-S-01). setup-vfio never keeps the running kernel's image as the fallback, and as root it refuses `fallback-default` when the default boot entry would keep the host driver, and `default-entry-unknown` when it cannot read the default entry (R6-H-02); as root `gpu-binding` warns when the default entry is changed to such an entry later (sections 4.2 and 6.2, R5-S-04). The plan of remove-vfio and the preview of a setup-vfio rollback say that these VMs will not start after the restart (section 6.2, R4-tests-NF-09). The guard's `gpu-in-use-by-host` names the host driver and points to `check` for the fix (R5-S-08); `check`'s `domain-guard` always shows it, a start only if the hook runs before libvirt's hostdev check (section 8, H-10, R4-tests-NF-03). Until H-9 the GUI shows the ERROR without a Fix button, and the user runs `sudo bluevm-host setup-vfio` in a terminal (DV-19, R4-tests-NF-10). A VM whose GPU hostdevs still say `managed='yes'` can instead reach libvirt's runtime detach when early binding is not active, unless the hook's guard refuses the start first (H-10), and always without the hook; `domain-guard` warns about it whatever driver the card has (section 8 item 2, R4-S-03, R5-tests-F-05). H-10 records the refusal on the reference host. |
| A dracut failure, kill or crash leaves a kernel without a usable initramfs | Per-kernel backups and restore. The default kernel goes last. Rescue and fallback images are untouched. Children keep the setup lock. The temp image of the step's own failed, killed or crashed `dracut` call is removed by the undo whatever its age (S-R2-02); another `.tmp` leftover is removed by the undo only when it is more than 60 s old by `env.clock()` and younger than the record (minus 60 s), and otherwise named; every leftover is swept before the next build, also after `--abandon` (SEC-03). The disk-space floor is max(1 GiB, 5 %). |
| A grubby change breaks boot | Only fixed tokens, through grubby, verified by multiset. The rescue entry keeps the old arguments. The recovery text is generated from the actual change. AMD needs no parameter at all. |
| A package manager or another tool changes kernels at the same time | Detection by comm and exe. A program that works on boot files outside the rpm lock (kernel-install, dracut, grubby) refuses before any change and fails an apply step; the package managers (dnf, dnf5, dnf-3, rpm, yum, and the D-Bus daemons PackageKit and dnf5daemon), which mostly change nothing, only add a note, and a re-scan during an undo or restore only logs (S-NF-07), except that the initramfs undo waits up to 300 s for a running `dracut` or `kernel-install` and otherwise leaves that kernel to the manual steps, so it never deletes or overwrites a foreign build's files (R1-SEC-NF-03). The rpm transaction lock is held during kernel-argument and initramfs steps, so no transaction of a package manager can run then; one that already runs holds the lock and refuses the operation. Verification after apply. Residual risk: after a `kill -9` of the helper, an orphaned dracut keeps the setup lock but not the rpm lock, because POSIX record locks belong to the process. |
| A routine kernel update removes kernels before a rollback | Removed kernels are "gone": skipped, not drift and not a failure (SEC-09). |
| A record can never be rolled back (lost backup, manual repair) or cannot be read | `rollback --abandon` with the manual steps. The emergency exits run beside non-overlapping open records. An invalid or unparseable record blocks every change, except the emergency exits that do not overlap the operation named in its txid, until `--abandon` keeps a copy and closes it (SEC-08, R1-SEC-NF-02). No record refuses another's `--abandon`, and an open record's rollback is refused only by a blocking record whose change ids overlap its own, so several open or invalid records, as a downgrade leaves them, are resolved one at a time and never lock each other (S-R2-01). |
| A crash, failure or abandon is not visible in `check` and `history` | Every record state change also writes the journal; the opening entry comes before the record; `reconcile()` corrects a journal that lags after a crash, and root reads the records themselves plus the journal-only `interrupted` and `lost` entries, so root and unprivileged views agree after reconcile (S-NF-03, R1-tests-NF-D). |
| A libvirt call hangs while the root helper runs | Every libvirt call runs under `LIBVIRT_DEADLINE_SECONDS` and a timeout is treated as unreachable libvirt; every other wait is bounded (section 2, SEC-18). |
| Runtime hugepage allocation fails after long uptime | Compaction and one retry, a clear message with numbers, `hugepages alloc` right after boot, and 1G or boot-time modes later (O-14). |
| systemd-oomd or memory pressure hurts the desktop after a large reservation | `HOST_MIN` 4 GiB, 2 GiB available after the reservation and an overhead estimate, and a warning below 6 GiB. Measured in H-11 (O-4). |
| Two blueVM VMs start at once, or a release or free is interrupted | One flock, pending-need accounting, and the write-ahead states `allocating` and `releasing`, so a pool is lowered at most once. Another VM's pages are protected. |
| `free --stale` deadlocks with libvirt or frees a starting VM's pages | Libvirt is queried with no blueVM lock held. Only unchanged, older, inactive ledgers are released. `free` refuses `vm-starting`. |
| Signals, terminal hangup or logout during a change | A cancel flag at safe points. Restores always finish. Job-control stops are ignored. A logind inhibitor is held. Residual risk: freezing or killing the caller's cgroup (O-21). |
| Root runs user-writable code (source checkout) | The GUI needs `BLUEVM_DEV_PKEXEC=1`. Root runs from an untrusted tree warn. `install-hooks` from a checkout needs `--from-source`, which is recorded. |
| A caller steers the root process (URIs, environment, umask, fds, rlimits, signal dispositions and mask, bytecode) | No URI or path options. An isolated `-IB` wrapper with umask, fd, signal, rlimit and environment hygiene: every catchable signal is reset and the mask cleared, so an ignored `SIGCHLD` cannot hide a child's failure (S-NF-08). No bytecode written. Fixed log path. |
| The tool runs in a toolbox or container | Changing commands refuse with `container` (SEC-34). |
| A passthrough device would take host storage or input | The hook guard, the `check` domain guard and setup-vfio's `usb-input` refusal, covering `<disk type='nvme'>` controllers and Bluetooth keyboards; disk and hostdev types the parser does not classify are refused (S-NF-01, S-NF-02). Volumes are a documented gap of the hook; `check` resolves them through libvirt and reports a volume it cannot look up (section 4.2 check #7, R6-H-03). For a managed PCI device, an `nvme` controller included, the hook's refusal comes before libvirt's own detach only if the hook runs first (section 7.7, H-10, R4-S-02); the `check` domain guard reports such a domain before any start. |
| The RPM is removed while blueVM state is still applied | Documented manual removal of every artifact, a warning `%preun` (O-2), and `check` showing an outdated hook. |
| A user edits a managed file by hand | Drift refuses the rollback with the details. `--abandon` after a manual repair. Foreign files are never overwritten. |
| `/var/lib/bluevm` is lost | `remove-vfio` and `remove-hooks` work from the file markers. The inverse grubby command is printed after apply as step 4 of the recovery text, and BLUEVM-HOST.md lists it for every token combination (SEC-20). |

---
## 19. Review disposition

"Accepted" means the required change is in this spec as asked. "Partly" means the goal of the finding is met, but in a different way or with a part deferred; the row says which part and why. No finding was rejected.

Sections 19.1 and 19.2 describe v2. Section 19.3 records how v3 resolves the 38 items that the cross-check of v2 left open: review findings whose v2 fix was judged partial, and the new findings `S-NF-*` (security) and `T-NF-*` (testability). For those ids its rows replace the v2 rows. It also records the nine findings of the first verification of v3, the security findings `R1-security-R1-SEC-NF-*` (cited in the text as `R1-SEC-NF-*`) and the testability findings `R1-tests-NF-*`, and the rows of the four items that verification judged partial (T-05, T-11, T-NF-05, T-NF-10) are updated in place. Finally it records the five findings of the second verification of v3, `R2-security-S-R2-*` (cited in the text as `S-R2-*`) and `R2-tests-R2-tests-NF-*` (cited as `R2-tests-NF-*`), and the rows of the four items that the second verification judged partial (R1-security-R1-SEC-NF-01, R1-security-R1-SEC-NF-02, T-05, T-NF-05) are updated in place. Its line numbers (`l.NNN`) refer to the text of the third round and were not renumbered when later rounds shifted the text; the sections they name are the reference (R5-tests-F-08). Section 19.4 records how the four findings of the third verification of v3, `S-R3-01` (security) and `R3-tests-NF-A` to `R3-tests-NF-C` (testability), and the owner's approval of O-W17 were closed, and how the findings of the fourth verification were closed: its partial verdict on O-W17, the security findings `R4-S-01` to `R4-S-10` and the testability findings `NF-01` to `NF-11` (cited as `R4-tests-NF-01` to `R4-tests-NF-11`); it cites sections only. Section 19.5 records, in the same way, how the findings of the fifth verification were closed: its partial verdicts on O-W17, the security findings `R5-S-01` to `R5-S-10` and the testability findings `F-01` to `F-10` (cited as `R5-tests-F-01` to `R5-tests-F-10`, so that they are not confused with `NF-*` ids or the fact citations `[F: x.y]`). It also records how the sixth verification, which checked that revision, was closed: its partial verdicts, the security findings `R6-H-01` to `R6-H-11` and the testability findings `R6-T-01` to `R6-T-11`. Section 19.6 lists the findings of the seventh verification, which checked the revision of section 19.5. None of them is a blocker or major, so the design review ended there; each row names the slice that fixes it.

### 19.1 Security review (`review-security.md`)

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| SEC-01 | blocker | accepted | `--connect` is removed from every command. `check` and `hugepages free --stale` use the constant `qemu:///system` through `env.connect()` (§3.2, P4-12, DV-13). argparse uses `allow_abbrev=False` and no `fromfile_prefix_chars` (§3.3). Tests: the ext, `socket=`, `test:///file` and magic URIs exit 2, privileged and unprivileged, and spies show `getConnection` is never called (§12.3 hostcli). §10 point 3 lists every root-reachable input with its validator. `check` and `history` use `auth_admin` through pkexec (O-5, §9.1). |
| SEC-02 | major | accepted | blueVM-owned wrapper template `data/bluevm/bluevm-host.in` (`#!@PYTHON@ -IB`). Its prologue sets umask 022, fixes fds and rlimits, scrubs the environment and disables bytecode before `virtinst` is imported (§3.1, §11.2, DV-17). `./bluevm-host` re-executes itself with `-IB` when root and has the same prologue. Tests cover the shebang, the identical prologue, and a umask-0 subprocess run that checks umask 022, `dont_write_bytecode`, isolation and that no `__pycache__` is created (§12.3 hostrun, registration). |
| SEC-03 | major | accepted | Signal guard (§5.1): SIGINT, SIGTERM, SIGHUP and SIGQUIT set a cancel flag that is acted on at safe points; job-control signals are ignored; restores always finish; exit 6. Children run in their own session and are killed as a group on timeout. The setup-lock fd is passed to children, so an orphan keeps the lock (exit 11 for a run that reaches it; an apply is refused before that, exit 8). Output happens only after unlocking. Leftover `.tmp` images are removed (§6.2 undo rule 6). A logind block inhibitor is held. Tests per signal and step, and for a held lock (§12.3 txn). `systemd-run --scope`, which the review only asked to consider, is O-21. |
| SEC-04 | major | accepted | `host_inventory()` covers mountinfo, swaps, btrfs members, slaves, partitions, whole disks and the ESP, each mapped to PCI. `guard_domain()` refuses block, storage, SCSI and writable filesystem sources that resolve to host storage or a partition of a host disk, refuses `host-input`, and includes `interface type='hostdev'` (§7.3, §7.7). One pure function serves the hook and `check` (`domain-guard`); no GUI calls it in Phase 4, and the wizard keeps its own start gate (R5-S-07, §7.7). Hot-plug and volume gaps are documented. Fixture tests cover each case (§12.3 qemuhook). Interpretation of item 3: keyboard-capable HID devices and controllers with a keyboard below them are refused; mice and game controllers pass, because host recovery needs a keyboard (DV-21, O-20). |
| SEC-05 | major | accepted | The selinuxfs access query for `virtqemud_t` → `virt_hook_t` (execute, read, open, getattr, map) and the permissive flag (§4.1). `install-hooks` refuses `selinux-hook-denied` (§6.3). `check` reports `selinux-hooks`: a warning while the hook depends on the permissive domain, an error advising `remove-hooks` when execution is denied (§4.2 #9). The boolean is dropped everywhere; O-16 is a minimal policy module. §18 row rewritten. H-6 is extended with `sesearch` and an enforcing test on a disposable VM only. A tmpfiles.d entry creates `/run/bluevm` (§11.2, §7.10). |
| SEC-06 | major | accepted | `free --stale` queries libvirt before taking the lock and records boottime T. Under the lock it releases only ledgers that are unchanged, created before T and inactive (§6.4). Rule: no libvirt call, prompt or output while `hugepages.lock` is held, tested with a fake connection that raises (§12.3 hugepagecmd). `free` refuses `vm-starting`. §10 makes no deadlock claim for the helper. |
| SEC-07 | major | accepted | Floors (§7.1, §7.4): `HOST_MIN` 4 GiB, and 2 GiB available after subtracting the pages plus an overhead estimate (512 MiB plus the video and shmem sizes from the XML, §7.3 step 7). Warnings below `plan.HOST_RECOMMENDED_GIB` in `check` (#11) and `alloc` (§6.4). Refusals show the numbers and floors. H-11 measures MemAvailable, PSI, zram, oomd and allocation time. O-4 starts from these defaults. Constant tests tie them to plan.py. |
| SEC-08 | major | accepted | `remove-hooks` and `remove-vfio` run beside open records whose change ids do not overlap (§5.5). New `rollback TXID --abandon` shows the current and recorded state and the manual steps, then closes the record (§5.5, DV-20). `check` advises `--abandon` after a manual repair (§4.2 #1). Test: lost backup → `rollback-failed` → `--abandon` → `remove-vfio` (§12.3 vfio). |
| SEC-09 | major | accepted | Removed kernels and boot entries are "gone": not restored, not rebuilt, not counted as drift, and listed in the preview (§5.5 rollback step 4, §6.1 drift and verify_undone, §6.2 undo rule 1). Tests in S4 and S5: apply, two kernels installed, the two oldest removed, rollback exits 0. |
| SEC-10 | minor | partly | Item 1: refusal `entries-differ` unless a removed or replaced token is in every entry, in `/etc/kernel/cmdline` and in `GRUB_CMDLINE_LINUX`. Item 3: `igfx_off` becomes `intel_iommu=on,igfx_off` and is never dropped; other values are `existing-value`. Item 4: root-only facts only add refusals (§5.3). Item 5: tests for each. Item 2 is met differently: duplicated keys are refused (`duplicate-args`) instead of being removed once per occurrence, which keeps undo exact (T-16). FakeGrubby still implements first-match removal (§12.2). |
| SEC-11 | minor | accepted | The recovery text is generated from the actual add and remove sets and explains how to show Fedora's hidden GRUB menu (§6.1). A second, per-entry grubby call keeps the rescue entry on the old arguments, and the text names it as the fallback; without one it says no entry kept them. No file is restored byte for byte any more, so grubby's own mtime order between `/etc/kernel/cmdline` and `/etc/default/grub` stays as it is. |
| SEC-12 | minor | accepted | InitramfsStep undo (§6.2): an image equal to `before` is left alone; with a backup and an `after` that is equal or unknown, the backup is restored; regeneration only without a backup. The plan reports the rescue entry. Without one, the oldest kernel keeps its image as a fallback and the plan says so; section 19.5 changes this to the recorded fallback or the oldest kernel that is not the running kernel (R5-S-04, §6.2). |
| SEC-13 | minor | accepted | HostWriter picks the staging directory from the target, so every create, replace, undo and restore for `qemu.d` stages in `/etc/libvirt/hooks` (§5.2 step 3). The §5.2 text and §10 point 5 are corrected. `check` reports, and `remove-hooks` and `install-hooks` remove, executable `.bluevm-*` strays (§4.2 #8, §6.3). Tests at the fault points of apply and rollback show that `qemu.d` holds only final files (§12.3 hostwrite, hooks). |
| SEC-14 | minor | accepted | Before anything else the prologue opens `/dev/null` on closed fds 0–2 and raises soft rlimits to the hard limits (as root: unlimited FSIZE, CPU, AS, DATA, NPROC; NOFILE ≥ 1024). Privileged runs log only to `/var/log/bluevm-host.log` (0600, `O_NOFOLLOW`) and never under HOME or XDG (§3.1, §10 point 2). Tested with shims (§12.3 hostrun). |
| SEC-15 | minor | accepted | `package_managers()` detects dnf, dnf5, dnf-3, rpm, yum, packagekitd, dnf5daemon-serv, kernel-install, dracut and grubby, by comm and by `/proc/<pid>/exe` (§4.1). The scan is repeated before every grubby and dracut call (Runner template step 5). The rpm transaction lock is held during kernel-argument and initramfs operations (§5.1). H-21 confirms it on hardware. |
| SEC-16 | minor | accepted | `disk-space` refuses unless max(1 GiB, 5 %) stays free after the backups (§6.2). The plan shows `backup_bytes`. Image backups are kept only for the newest applied vfio record per kernel; older rollbacks regenerate, and the preview says "Rebuild (backup pruned)". What backups contain is documented (§5.6, S11). |
| SEC-17 | minor | accepted | `hostclient` runs a source-tree helper as root only with `BLUEVM_DEV_PKEXEC=1`, otherwise `HelperUnavailable` (§9.2). Root runs from a checkout not owned by root print a warning (§3.1). `install-hooks` from an untrusted code directory requires `--from-source`, and the record stores `from_source` and `code_dir` (§6.3, §5.6). |
| SEC-18 | minor | accepted | No client-side timeout or kill for privileged runs. The helper enforces its own deadlines and restores. The GUI waits in a worker thread, shows the run as not cancellable and handles `PermissionError` (§9.2, §9.3). |
| SEC-19 | minor | accepted | Rollback now runs preview → confirm → lock → reload and recompute → digest comparison (exit 10) → undo (§5.5 rollback steps 1–8). Tested (§12.3 txn). |
| SEC-20 | minor | accepted | Manual removal of every artifact is documented (§11.6, S11). A warning-only `%preun` is part of O-2. Higher-format ledgers are foreign: never counted, never deleted (§7.5). `check` shows the installed and packaged hook format and sha256 (§4.2 #8). |
| SEC-21 | minor | accepted | H-9 is a gate: `GUI_ACTIONS["setup-vfio"]` stays False until it is verified (§9.2, DV-19). After H-9, the post-apply notes and the `boot-vga` error print the tested escape. Until then they tell the user to keep SSH or another login and the monitor on the motherboard output (§6.2, §4.2 #5, §14 C). |
| SEC-22 | nit | accepted | The polkit DTD header is used and tested (§9.1). |
| SEC-23 | nit | accepted | Ledgers store no VM name; they are 0600 files in a 0700 directory (§7.5). `status` resolves names through libvirt (§6.4). |
| SEC-24 | nit | accepted | Control characters in VM names and paths are escaped as `\xNN` in hook messages and logs (§7.3 step 9) and by `printable()` in CLI text (§3.6). |
| SEC-25 | nit | accepted | `resolve_hook()` allows exactly `[HOOK_PATH, "--self-test"]`, non-mutating, owner and mode 0755 checked, with a 30 s timeout (§5.1). |
| SEC-26 | nit | accepted | DirStep runs `restorecon` and checks the label. Labels are defined as the policy default and compared with `restorecon -n -v` (§5.2 step 7, §5.4). |
| SEC-27 | nit | accepted | The libvirt-group advice says that membership is equivalent to administrator rights and offers the per-connection password prompt as the alternative (§4.2 #14, §10 point 15). |
| SEC-28 | nit | accepted | The hook shebang is `#!/usr/bin/python3 -IB`; the header check and its test are updated (§7.1, §6.3). |
| SEC-29 | nit | accepted | Ledger times and staleness use `CLOCK_BOOTTIME`. `started` takes the lock with a 5 s timeout and only logs on expiry (§7.4, §7.5). |
| SEC-30 | nit | accepted | The allowlist is matched one path component at a time with `fnmatchcase`; `**` is allowed only as the last component. Tested (§5.2, §12.3 hostwrite). |
| SEC-31 | nit | accepted | Records are validated on load: paths in the allowlist, backup-name regex, kver regex without a leading `-`, modalias regex, hashes and types. An invalid record is refused, and only `--abandon` accepts it (§5.6). |
| SEC-32 | nit | accepted | `find_marker()` runs a bounded pull parse. Exit 1 only after the blueVM marker is found; a foreign or undecidable document exits 0 with a log line. Tested (§7.3 step 6, §12.3 qemuhook). |
| SEC-33 | nit | accepted | SIGHUP reload stays the default. If H-12 forces `try-restart`, `install-hooks` and `remove-hooks` refuse `vm-starting` while a blueVM ledger is starting or allocating, and warn about operations in progress on other VMs (§6.3). |
| SEC-34 | nit | accepted | Changing commands refuse with exit 8 `container` (§6, §4.1 `container_state`: `/run/.containerenv`, `/run/.toolboxenv`, `/.dockerenv`, `/run/systemd/container`, and `container=` in `/proc/1/environ` as root, which is what `systemd-detect-virt --container` reads). `check` has a `container` error (§4.2 #2). |

### 19.2 Testability review (`review-tests.md`)

| ID | Severity | Disposition | What changed |
|---|---|---|---|
| T-01 | blocker | accepted | One `Runner.run()` template holds the argv[0], step, tripwire and package-manager rules; `RealRunner` and `FakeRunner` override only `_execute()` (§5.1). `RealRunner(env, popen=...)` is tested on a fake root with a recording popen. Store bookkeeping is defined: no labels for store files, and `restorecon` only on the three store directories (§2). The hook self-test is one explicit allowed argv. The FakeRunner self-test handler runs the copied bytes through `runpy`. The real `SELinuxLabeler` runs over FakeRestorecon in setup-vfio, setup-iommu and install-hooks tests on an SELinux-enabled fake root (§12.2, §12.3). |
| T-02 | major | accepted | `HostFS(root, deny=ROOT_ONLY_PATHS)`, installed by `make_env(euid=1000)`: strict reads raise `PermissionError`, lenient reads fail the test. HostWriter, TxStore, Ledger and xattr reads check the same set. No chmod-000 or chown tests; `trusted_uid` varies instead (§12.1). The digest-equality tests run with the denying HostFS (S4, S5). |
| T-03 | major | accepted | `TxStore(env)` and `Ledger(root=...)` derive every path from the root and are tripwired, like the hostclient default spawn, the default `connect()`, NSS, the selinuxfs query, the rpm lock and the inhibitor (§2.1). A tripwire matrix runs each default with each environment variable alone. The autouse `bluevm_isolation` fixture allows only `sys.executable` subprocesses (§12.1). |
| T-04 | major | accepted | `env.process_setup()` (chdir) and `env.signal_guard()` are HostEnv seams with recording fakes. Umask is set only in the wrapper and script prologue, never in `main()`. The production implementations are tested with monkeypatched `os` and `signal`. `run_cli` turns an escaping `KeyboardInterrupt` or `SimulatedCrash` into `pytest.fail`. The isolation fixture asserts that cwd, umask and signal handlers are unchanged (§2.1, §12.1, §12.2). |
| T-05 | major | accepted | Frozen-copy crash simulation: `copytree(symlinks=True)` at the fault point, then recovery on the copy with a fresh HostEnv. It is parametrized over HostWriter points, mutating calls and undo points for every transactional command (§12.2). New rule: no state-writing `finally` in the engine or steps (§5.5). `alloc_manual` writes an `allocating` ledger before the pool write, and a failure between the write and the save is tested (§7.4, §12.3 qemuhook). |
| T-06 | major | accepted | Write-ahead `releasing` state with `pool_at_release` and `target`, and `protected_pages` for other ledgers' pages. The same scheme applies to `free` and `free --stale` (§7.4). Tests interrupt between the write and the delete, rerun, and require the pool to be lowered exactly once (§12.3 qemuhook, hugepagecmd). |
| T-07 | major | accepted | `STEP_KINDS` maps kinds to `"module:Class"` strings resolved lazily; unknown kinds are refused. Tests: a subprocess that imports only `txn` loads every kind, and every `Step` subclass is registered (§5.4, §12.3 txn). |
| T-08 | major | accepted | S0 is merged into S1. All simulators live in `tests/bluevm_fakes.py`, coordinator-owned and append-only. The `%files` lines, policy and tmpfiles entry land in S1. Registries get one line per slice, and the registration test is data-driven. The MESSAGES/HOOK_CODE_TEXT check is in S8. The `TEST_ENV_VARS` constant check is replaced by a behavioural test. The cpuinfo parser is in S1, and S1's acceptance is the host checks plus the provider mechanism. Explicit order (§13). One difference: `hostfs.py` and `tests/test_bluevm_util.py` belong to S1, not S2, because S1 already needs the public tripwire and the strict reads. |
| T-09 | major | accepted | SysfsBuilder sets every mode explicitly. Production sets final modes with `fchmod`/`chmod` after creating files and directories (HostWriter, Ledger, TxStore). Key paths run under umask 077 and 002. The packaged hook and helper paths are injectable (`env.code_dir`, `env.packaged_hook_path`, `helper_path(srcdir, trusted_uid, ...)`). The mode of `./bluevm-host` is checked with `git ls-files -s` (§5.2, §7.5, §12.1, §12.6). |
| T-10 | major | accepted | SysfsBuilder writes only relative links, and a self-test checks it. `PoolIO.resolve()` uses its own readlink loop: absolute targets are re-rooted, escapes refused, `realpath` never used. A differential test against HostFS and a call-recorder test show nothing outside the root is touched (§7.6, §12.3 qemuhook). |
| T-11 | major | accepted | `tests/test_bluevm_hostflow.py` (S12) runs check → setup-iommu → setup-vfio → `simulate_reboot` → install-hooks → the installed hook's lifecycle → check → two rollbacks, and requires the start tree back (§12.5). |
| T-12 | major | accepted | A read-only matrix over `check`, `history`, `hugepages status` and every `--dry-run`, privileged and unprivileged: `tree_snapshot(exclude=())` unchanged, no mutating calls, no PoolIO or Ledger writes, one JSON object (§12.5, `assert_read_only`). |
| T-13 | major | accepted | Lock seams: `monotonic` and `sleep` are injected into the TxStore and Ledger locks, and the fake sleep advances the fake clock. A recording-lock test shows `read_pool`, `pending_need`, `set_persistent` and `save` happen inside the lock (§5.6, §7.5, §12.3). |
| T-14 | minor | accepted | The `make_env` clock advances on every call and `rand_hex` is a counter. Txid directories are created with an exclusive mkdir and retried on `EEXIST`. A forced-collision test exists (§2.1, §5.6, §12.3 txn). |
| T-15 | minor | partly | `run(..., check=True)` raises `CommandError`; a timeout kills the process group and raises `CommandTimeout`; the fakes go through the same template (§5.1). §16 ties each simulated behaviour to an H item. Transcripts are captured in checklist part J and replayed in S13, after the hardware run, because they cannot exist before it. Words that codespell flags are changed in the blueVM text; the upstream `tests/data/codespell_dict.txt` is not edited. |
| T-16 | minor | partly | Applied: setup-iommu adds and removes only fixed tokens through grubby, undoes with the inverse call, verifies by multiset and does no byte restores (§6.1, DV-18); `--clean-invalid` and `--discard-later-changes` are removed; digest equality stays best effort, and the exit-10 path is tested. Not applied: the host-storage guard stays in the hook, because SEC-04 requires the refusal at start time. Its risk is reduced: `guard-unverified` instead of a crash, the inventory self-test in `install-hooks`, and the `host-devices` and `domain-guard` checks before any start. History details and retention stay, because SEC-16 needs them. |
| T-17 | minor | accepted | The POTFILES and meson source-list checks run in both directions. The AST skip scan covers xfail, importorskip, `unittest.skip` and `bluevm_fakes.py`. The `.ui` registration check moves to the GTK-free registration test. Import rules: no Gtk, Gdk or virtManager, and Gio only in `hostrun`. `ast.parse(feature_version=(3, 9))` runs on every new file. pyproject is unchanged, so no TOML parsing is needed (§12.3 registration). |
| T-18 | minor | accepted | Module baseline from `python3 -I -c pass`; hook children run with a fixed minimal environment. The root-script test uses `utils.TOPDIR` and `XDG_CACHE_HOME`. `main()` parses arguments before building HostEnv. Unhandled operations construct no syslog, PoolIO or Ledger. The stdout AST rule covers `sys.stdout`, `sys.__stdout__` and `os.write`, and the stdout tests use `capfd` (§7.3, §7.9, §12.3). |
| T-19 | minor | accepted | Negative tests for each listed check: group-writable and wrong-owner parents, allowlist segments, `resolve_tool` negatives, sysfs id, modalias, `modprobe -R` (`bad-tool-output`), UUID and BDF validation, threshold boundaries, `pending_need` with another page size, Ledger owner and mode, `bad-xml` at started and release, the final re-verify, a default-index change, the `st_dev` seam, and untranslated JSON fields (§12.3). The §5.2 text is fixed, and `qemu.d` is checked at every fault point. argv[0] outside `TOOLS` is refused by the template, and a test asserts that the dangerous tools are absent. |
| T-20 | minor | accepted | `tests/data/testdriver/bluevm-ref.xml` matches `reference_host()` with the real reference IDs, BDFs and groups, and a test compares the two (§12.2, §12.3 fakes). Rebasing `_FakeHost` was optional and is not done. |
| T-21 | minor | accepted | Resolved by SEC-01: with no `--connect` there are no remote URIs, so the local HostFS always describes the host being checked. Test-driver connections keep the injected root (§4.4). |
| T-22 | minor | accepted | `--json` never prompts: without `--yes` it exits 3 with a JSON refusal (§3.4). `run_cli` swaps `sys.stdout` and `sys.stderr`. A parametrized test over every command requires one JSON object with `obj["exit"]` equal to the return code (§12.3 hostcli). |
| T-23 | minor | accepted | The gate runs test_dist with `-k "not appstream"`, judges pytest and pylint as deltas against the recorded baseline, lints the new files plus `./bluevm-host` and the template explicitly, runs `test_checkprops` through the propcheck plugin, and compares the `meson install --destdir` list with `%files` (§12.6). |
| T-24 | minor | accepted | Public `hostfs.tripwire_armed()`. `before` and `after` are initialized in `Step.__init__`. The source helper path comes from `virtinst.__file__`, with `srcdir` and `trusted_uid` parameters. `stat` is in the hook allowlist. MESSAGES use named fields and `HOOK_CODE_TEXT` uses `%(name)s` (§1.2, §5.4, §7.8, §9.2). |
| T-25 | nit | accepted | The `pyproject.toml` change is dropped. The gate and pre-commit lint `./bluevm-host` explicitly (§1.3, §11.5). |
| T-26 | nit | accepted | §11.5 codespell text corrected. Kernel ordering: distinct mtimes in fixtures, version as tie-break. `tree_snapshot` includes uid and gid. `make_env` uses the owner ids, a fixed `disk_free` and `environ={}`. The hostclient spawn kwargs are asserted. vfio golden files go through `utils.diff_compare`. A private test-driver connection with `undefine` in `finally`. The ARSITEKTUR location table is updated in S11 (§4.1, §11.5, §12.2, §12.3, §13). |

### 19.3 Cross-check of v2 (changes in v3)

One row per open item of the v2 cross-check, followed by one row per finding of the first and of the second verification of v3. Overlapping items were fixed once; their rows name the item that carries the fix. "H-n" is the hardware confirmation of section 16; it confirms a fact the design already handles safely and blocks no slice.

| ID | Disposition | Sections and lines | Fix |
|---|---|---|---|
| T-01 | fixed | §2 l.162; §2.1 l.193, 219; §5.1 l.634-640, 657-664; §12.1 l.1620; §12.3 l.1724; §13 l.1917 | The Runner template applies the tripwire before `_authorize`, and `RealRunner(env, popen=None)` raises `HostAccessForbidden` in its constructor while the tripwire is armed, so no tool is looked up or spawned (details in T-NF-01). |
| T-02 | fixed | §3.9 l.494-503; §4.1 l.517, 519; §5.3 l.761; §6.2 l.1045, 1062; §6.3 l.1092, 1104; §12.1 l.1624-1630; §12.2 l.1687, 1689; §12.3 l.1718, 1742, 1800, 1816, 1841 | Equal unprivileged and root digests on the fresh and the configured reference host are required for all five transactional operations; install-hooks and remove-hooks list no root-only stray paths in their changes; the deny model follows T-NF-02. |
| T-03 | fixed | §2.1 l.200-221; §3.1 l.344; §7.3 l.1246; §7.9 l.1394; §12.1 l.1638; §12.3 l.1725, 1833; §12.5 l.1873 | Closed by T-NF-08: every host-touching `HostEnv` field, `log_path`, `disk_free` and `process_setup` included, is tripwired and listed in `HOST_DEFAULTS`, and so is the hook's default logger; R1-tests-NF-B adds `root` and R1-tests-NF-C widens the recording shim. |
| T-05 | fixed | §5.4 l.799-800; §5.5 l.823, 839-842, 845, 848, 851; §5.6 l.862-874, 928; §6.1 l.973-987; §12.2 l.1693-1699, 1704; §12.3 l.1713, 1770-1773, 1797, 1810, 1814, 1844; §13 l.1919, 1921, 1922, 1924 | Closed by T-NF-05 (addressable fault points; windows read from disk, `pre-txid` included; three recorded runs per transactional command, so the automatic restore and the rollback are crashed too; parts already at their before stage are never drift, so an interrupted rollback runs again, now also for a seeded `/etc/kernel/cmdline` between the inverse grubby call and its removal and for a `DirStep` crashed before its `applied` save) and by T-NF-03 with R1-tests-NF-D (crashed records and the `interrupted` and `lost` txids visible to `check` and `history`, as root and unprivileged). |
| T-06 | fixed | §7.4 l.1293-1297; §12.3 l.1827, 1854; §13 l.1920, 1923 | Closed by T-NF-04: the `releasing` branch never writes below the other ledgers' pages. |
| T-08 | fixed | §1.1 l.78, 90-91; §1.2 l.126; §2.1 l.193-196, 211; §12.2 l.1683-1687; §12.3 l.1714; §13 l.1917-1922 | Closed by T-NF-06: `SIMULATORS` and `ENV_SEAMS` registries with per-slice appends, lazy seams, `FakeVirtqemud`, and an S1 acceptance through `hostcli.main()`. |
| T-09 | fixed | §2.1 l.206-207; §3.1 l.334; §6.3 l.1082; §11.5 l.1596; §12.2 l.1703; §12.3 l.1717; §12.6 l.1890 | Closed by T-NF-12 (copies inside the fake root with explicit modes, a trust walk that stops at the root) and T-NF-11 with R1-tests-NF-E (S1's handoff stages mode 100755 once; the gate's mode check only reads the index). |
| T-10 | fixed | §7.6 l.1336-1350; §12.3 l.1832; §13 l.1920 | Every `PoolIO` method resolves its path through `resolve()` and opens the result with `O_NOFOLLOW` and `O_CLOEXEC` (directories listed through the fd, `exists` by `lstat`, links read on the resolved parent); the recorder test covers every method. |
| T-11 | fixed | §4.2 l.569; §12.2 l.1672, 1675-1681, 1702; §12.3 l.1717; §12.5 l.1871-1875; §13 l.1926 | Closed by T-NF-10: an all-OK reference host whose `btime` lies one hour before `FIXED_NOW`, `simulate_reboot(env.clock())` moving `btime` past every `applied_at`, exit 0 required in the flow test, `btime` normalized in `host_tree()`, and `action="install-hooks"` on check #8. |
| T-NF-01 | fixed | §2 l.162; §2.1 l.193, 219; §5.1 l.634-640, 657-660; §12.1 l.1620; §12.3 l.1724 | `popen=None` means the production spawn, looked up at call time; the constructor tripwire fires when `popen` is None or the root is `/`; the isolation fixture wraps `subprocess.Popen._execute_child` in place and makes `os.posix_spawn` and `os.posix_spawnp` raise (with `subprocess._USE_POSIX_SPAWN` off, R1-tests-NF-A); a test shows that a default `RealRunner` on a fake root raises at construction and spawns nothing. |
| T-NF-02 | fixed | §3.9 l.494-501; §4.1 l.517, 519; §12.1 l.1624-1630; §12.2 l.1687, 1689; §12.3 l.1718, 1742, 1753; §13 l.1918; §14 l.1963; §16 l.2104, 2132 | `ROOT_ONLY_PATHS` entries have the kinds `dir`, `file` and `link`, so unprivileged `lstat` and existence tests work where Fedora allows them; `/boot/efi` is a `dir` entry (H-4 confirms the mode); FakeGrubby `--info=ALL` and `--default-index` and FakeLsinitrd fail for `euid != 0`; unprivileged `installed_kernels` and `boot_snapshot` are tested. |
| T-NF-03 | fixed | §4.2 l.562; §5.5 l.818-856; §5.6 l.862-874, 919-923; §6.5 l.1134; §12.2 l.1695-1698; §12.3 l.1770-1773, 1787, 1857; §13 l.1919; §18 l.2182 | `TxStore.open_record()` writes the journal entry before the record, `transition()` writes the record and then the journal for every state change (abandon included), `reconcile()` repairs the journal at each changing command, and root readers use `store.entries()`, the records plus the journal-only entries (R1-tests-NF-D); tests compare `check --json` and `history --json` with the records after crashes, exit 6, exit 7, rollback and `--abandon`. |
| T-NF-04 | fixed | §7.4 l.1293-1297; §12.3 l.1827, 1854; §13 l.1920, 1923 | The `releasing` branch uses `target = max(entry.target, protected)` and deletes the ledger when `P <= target`; tests: an interrupted release, a same-size `hugepages alloc`, then `free --stale` or the next prepare frees nothing. |
| T-NF-05 | fixed | §5.4 l.799-800; §5.5 l.823, 839-842, 848, 851; §5.6 l.867, 928; §6.1 l.973-987; §12.2 l.1693-1699, 1704; §12.3 l.1713, 1770, 1797, 1810, 1814, 1844; §13 l.1919, 1921, 1922, 1924 | `FaultPlan.at(point, nth, path, crash)` (non-crash faults raise `FaultInjected`); `crash_points(make, argv, fail=None)` takes each point's window from the files on disk (`pre-txid`, `none`, `open`, `closed`, the last including `rolled-back`) over three recorded runs per command (the command, its automatic restore through `fail="last"`, and its rollback), each window with stated outcomes; `ensure_layout()` is idempotent, rollback undoes every step that is not `pending`, and a part equal to `before` is already undone (never drift, no second grubby call), so an interrupted restore or rollback resumes with exit 0; `reconcile()` rule 1 deletes initramfs backups that a crash after `rolled-back` or `failed-restored` left; `run_cli(expect_crash=True)`; matrices for every transactional command and its rollback. Round 3: `KernelArgsStep` saves `seed` (the newest entry's arguments, from which grubby creates a missing `/etc/kernel/cmdline`) with the `snapshotted` status before the ALL call, compares every part with a before and an after stage computed from the record (a seeded file holding `seed` is at its before stage, never drift), skips the inverse grubby call when every part is at its before stage and always runs the seed removal, so a crash between the two is finished by running the rollback again; the bootargs crash matrix runs on the seeded, `off` → `on` and `igfx_off` fixtures; `DirStep` undo removes the directory for every status but `pending` when `before.exists` was false, so a crash before the `applied` save leaves nothing. Since R3-tests-NF-C the tests of `crash_points()` itself are in `tests/test_bluevm_txn.py` (section 12.3 txn, section 13 S3; R4-tests-NF-07). |
| T-NF-06 | fixed | §1.1 l.78, 90; §1.2 l.126; §2.1 l.193-196, 211; §12.2 l.1683, 1686-1687; §12.3 l.1714; §13 l.1917-1922 | The S1 base defines `SIMULATORS` and `ENV_SEAMS`, which later slice sections append to; `writer`, `labeler`, `pool_io` and `ledger` are created lazily with function-level imports; `FakeVirtqemud` answers `--version`; the S1 acceptance is `hostcli.main(["check"], env=make_env(...))`. |
| T-NF-07 | fixed | §1.2 l.114; §2.1 l.217; §5.1 l.610; §12.1 l.1638; §12.3 l.1742 | `HostAccessForbidden(RuntimeError)` is defined in `hostfs.py` and re-exported by `hostrun`; HostFS raises it, and the tripwire matrix requires it for every factory except the hook's three. |
| T-NF-08 | fixed | §2.1 l.208, 218; §3.1 l.344; §7.3 l.1246; §7.9 l.1394; §12.1 l.1638; §12.3 l.1725, 1833; §12.5 l.1873 | `HostEnv.__init__` raises `HostAccessForbidden` while the tripwire is armed when a `HOST_TOUCHING_FIELDS` field is not passed (`log_path`, `disk_free`, `process_setup` and, since R1-tests-NF-B, `root` included); the hook's default syslog logger raises `RuntimeError` under `TEST_ENV_VARS`; the runtime proof and the flow test pass a list logger. |
| T-NF-09 | fixed | §2 l.166; §2.1 l.213; §5.5 l.833-834, 851; §12.3 l.1774; §13 l.1919 | The engine sets `env.active_step` around `after_undo_all()` and `verify_undone()` for the step they run for, in the failure path and in rollback; a txn test runs a derived step's mutating call in `after_undo_all` through the shared template. |
| T-NF-10 | fixed | §4.2 l.569; §12.2 l.1672, 1677, 1679, 1681, 1702; §12.3 l.1717; §12.5 l.1871, 1874-1875; §13 l.1926 | The reference host is all-OK by construction (memory margins, an allowed exec check, the tmpfiles directories, `/proc/cmdline` written by the `simulate_reboot()` function, and `btime` one hour before `FIXED_NOW`); `simulate_reboot(now)` sets `btime` to `now`, and callers pass `env.clock()`, which is later than every `applied_at`, so check #1 gives no "Restart to apply" WARNING; the flow test requires exit 0 with only OK or INFO; `host_tree()` replaces the `btime` line; check #8 sets `action="install-hooks"`. |
| T-NF-11 | fixed | §1.1 l.91; §11.5 l.1596; §12.6 l.1881-1893; §13 l.1917; §15 l.2088 | The gate is plain `python3 -m pytest` commands with `PYTHONDONTWRITEBYTECODE=1` and `-p no:cacheprovider`; the propcheck plugin is the blueVM-owned `tests/bluevm_propcheck.py` (S1) with its own test; the mode of `./bluevm-host` is staged once by S1's handoff, and the gate only checks the index with `git ls-files -s` (R1-tests-NF-E). |
| T-NF-12 | fixed | §2.1 l.206-207; §3.1 l.334; §6.3 l.1082; §12.2 l.1703; §12.3 l.1717 | The code directory and the packaged hook are fresh copies inside the fake root at `/usr/share/virt-manager`, written with modes 0755 and 0644; `hostrun.code_trusted()` walks with `lstat` through HostFS and stops at `env.root`; a fakes self-test checks the copies and both `trusted_uid` outcomes. |
| SEC-03 | fixed | §5.4 l.801; §5.5 l.854; §6.2 l.1005, 1022, 1049, 1064; §12.3 l.1809; §13 l.1921; §18 l.2177 | `InitramfsStep.apply` of setup-vfio and remove-vfio first removes every root-owned regular `/boot/initramfs-<kver>.img.tmp` older than 60 s when no package manager is busy, records it and never undoes it; `disk-space` counts it as free; a "Nothing to do" plan prints the manual command; `--abandon` lists `pgrep -x dracut` before the `rm -f`. |
| SEC-04 | fixed | §0 l.58; §7.2 l.1196; §7.3 l.1236, 1240; §7.7 l.1364, 1375-1377; §10 l.1532; §12.3 l.1830-1831, 1847; §14 l.1983, 2037, 2039; §16 l.2123; §17 l.2165; §18 l.2192 | Closed by S-NF-01 (`nvme` disks, fail-closed parsing) and S-NF-02 (keyboards carried by a Bluetooth adapter). |
| SEC-06 | fixed | §2 l.168; §4.2 l.572; §6.3 l.1104; §6.4 l.1112, 1124-1128; §7.5 l.1327; §12.3 l.1845, 1851, 1855; §13 l.1922-1923 | The hook-lock rule (no libvirt call, prompt or output while `hugepages.lock` is held; ledgers read without the lock, names resolved afterwards) is stated in §2 and §7.5, and applied and tested in `status`, `alloc`, `free`, `free --stale`, `remove-hooks` and check #11. |
| SEC-08 | fixed | §4.2 l.562; §5.5 l.813-856; §5.6 l.862-874, 919-923; §6.5 l.1134; §10 l.1529, 1533; §12.3 l.1772-1773, 1780, 1784, 1813; §13 l.1919; §18 l.2181-2182 | The journal follows the records as in T-NF-03; an invalid record, unparseable included, blocks every changing command with `record-invalid` except the emergency exits outside the change-id class of the operation named in its txid (R1-SEC-NF-02); `--abandon` keeps it as `record.json.invalid` and writes a minimal valid `abandoned` record, and can be repeated after a crash. |
| SEC-10 | fixed | §6.1 l.969; §12.3 l.1793; §13 l.1924 | New root-only refusal `entry-value`: an entry, the rescue entry included, holds a token of a touched key that is not in the before-set computed from the world-readable inputs; tested with `intel_iommu=igfx_off` and `iommu=soft` on older and rescue entries. |
| SEC-12 | fixed | §4.2 l.566; §5.6 l.900, 919, 921; §6.2 l.1043, 1069; §12.3 l.1784, 1806; §13 l.1921; §14 l.2002 | Closed with S-NF-05: the recorded fallback is excluded from check #5's warning about images without the configuration and is reported as INFO. |
| SEC-14 | fixed | §3.1 l.273-287, 309; §10 l.1509; §12.1 l.1616; §12.3 l.1728; §13 l.1917 | The prologue test's shim lowers the soft limits before `execv`, and the hard ones only when a capability probe finds `CAP_SYS_RESOURCE`; the stub asserts every soft limit equal to its hard one, and `RLIM_INFINITY` with NOFILE of at least 1024 only with that capability (R2-tests-NF-A). |
| SEC-18 | fixed | §2 l.170-174; §2.1 l.200; §4.4 l.593-594; §5.1 l.612-613, 677; §6.3 l.1104; §6.4 l.1112, 1126; §9.2 l.1492; §12.3 l.1725, 1845, 1851, 1854; §13 l.1923; §18 l.2183 | Every libvirt call runs through `env.call_with_deadline(fn, LIBVIRT_DEADLINE_SECONDS)` (60 s); `LibvirtTimeout` counts as unreachable libvirt (in `free --stale` a refusal with nothing changed); every other wait of the helper has a stated bound. |
| SEC-20 | fixed | §5.6 l.919; §6.1 l.991-995; §6.5 l.1134; §11.6 l.1603; §12.3 l.1795; §13 l.1924, 1927; §18 l.2195 | The recovery text gains a step with the inverse `grubby --update-kernel=ALL` command; the step record stores `recovery: {text, inverse}` (strings, never run), printed after apply and by `history TXID`; BLUEVM-HOST.md tabulates it for every token combination. |
| S-NF-01 | fixed | §0 l.58; §7.2 l.1196; §7.3 l.1236, 1240; §7.7 l.1375, 1377; §10 l.1532; §12.3 l.1830, 1847; §13 l.1920; §14 l.2037; §18 l.2192 | `parse_domain` adds `./devices/disk[@type='nvme']/source[@type='pci']/address` (origin `disk nvme`) to the PCI functions; other disk types, an `nvme` disk without a PCI source and unlisted hostdev mode/type pairs go to `unverified`, which gives `guard-unverified` at prepare and in check's domain guard. |
| S-NF-02 | fixed | §7.7 l.1364, 1376; §12.2 l.1660-1661; §12.3 l.1830-1831, 1847; §13 l.1920; §14 l.1983, 2039; §16 l.2123, 2138; §17 l.2165 | Keyboards come from the key bits of `/sys/class/input/input*` as well as USB boot interfaces, each mapped to its USB device and PCI path; a bustype `0005` keyboard on a virtual (uhid) path marks every `/sys/class/bluetooth/hci*/device`, so the guard and `usb-input` refuse that adapter; H-23 confirms the paths. |
| S-NF-03 | fixed | as T-NF-03 | Closed by the journal rules of T-NF-03 and SEC-08; check #1 reads `store.entries()` as root (the records plus the journal-only entries, R1-tests-NF-D) and, unprivileged, says that the journal can lag after a crash. |
| S-NF-04 | fixed | §5.4 l.801; §5.6 l.923; §6.2 l.1058-1062; §6.5 l.1134; §12.3 l.1811; §13 l.1921 | Before its first undo, `InitramfsStep` saves every installed kernel outside its record whose image disagrees with the configuration being restored as `added-after`, rebuilds it in `after_undo_all`, checks it in `verify_undone` and lists it in the preview; drift ignores it. |
| S-NF-05 | fixed | §4.2 l.566; §5.6 l.900, 919, 921; §6.2 l.1043, 1069; §12.3 l.1784, 1806; §13 l.1921, 1927; §14 l.2002 | The record and journal store `fallback` (`"rescue"`, a kver or null); check #5 gives INFO for it and a WARNING when no boot entry without early binding remains; the notes and BLUEVM-HOST.md say that a fallback kernel lasts until a kernel update removes it. |
| S-NF-06 | fixed | §2.1 l.199; §4.1 l.526, 537-553; §4.2 l.570; §7.10 l.1400; §12.2 l.1677; §12.3 l.1753, 1847; §13 l.1918; §14 l.1973; §16 l.2124, 2139 | `hook_exec_access` asks selinuxfs `create` for the exec domain; without a transition it also requires `execute_no_trans`, with one `process:transition` and `file:entrypoint` (extended by R1-SEC-NF-01 with the caller's file and descriptor permissions and the "not verified" result); a scripted test denies only `execute_no_trans`; A.6 and H-24 query `execute,execute_no_trans` and the type transition. |
| S-NF-07 | fixed | §4.1 l.529; §5.1 l.679-683; §12.3 l.1776; §13 l.1918-1919; §14 l.1985; §16 l.2121, 2140; §18 l.2179 | `package_managers()` returns `busy` (dnf, dnf5, dnf-3, rpm, yum, kernel-install, dracut, grubby) and `daemons` (PackageKit, dnf5daemon); only `busy` processes and a busy rpm lock refuse (the latter advising to wait or run `pkcon quit`); an idle daemon adds a note; a re-scan during undo or restore only logs, except that the initramfs undo waits up to 300 s for a running `dracut` or `kernel-install` (R1-SEC-NF-03); H-21 confirms the residency. |
| S-NF-08 | fixed | §3.1 l.261-272; §5.2 l.739; §10 l.1509; §12.3 l.1724, 1728; §13 l.1917; §18 l.2190 | The prologue resets every catchable signal to `SIG_DFL`, restores Python's SIGINT, SIGPIPE and SIGXFSZ handling and clears the mask; the shim ignores SIGCHLD and blocks SIGTERM before `execv`; a RealRunner child exiting 1 raises `CommandError`, and `labeler.check` requires exit 0. |
| R1-security-R1-SEC-NF-01 | fixed | §4.1 l.526, 548-553; §4.2 l.570; §6.3 l.1084; §7.10 l.1400, 1404; §10 l.1531; §12.3 l.1753, 1842, 1847; §13 l.1918, 1922; §17 l.2161; §18 l.2174 | With a transition the exec check also requires `file` `read`, `open` and `getattr` from `Q` on `H` and `fd:use` plus `fifo_file` `read` and `write` from `D` on `Q`, and `AccessDecision.verified` is true only when `D` is `virtqemud_t`, so a separate hook domain gives INFO "not verified" in check #9 and the refusal `selinux-hook-unverified` in `install-hooks` (O-16 decides whether it may ever be accepted), with scripted tests that deny only `Q`'s `file:open`, only `fd:use` or only `fifo_file:read`. Round 3: section 4.1 step 4 lists the outcomes in order, and `selinux-hook-unverified` applies whenever `verified` is false and `selinux-hook-denied` (a denial in an enforcing domain) does not, so a transition whose only denials are permissive (only `Q`'s `file:getattr`, with `virtqemud_t` permissive as on F45) is refused too, and check #9's permissive WARNING then also carries the not-verified text; a hostinspect and an install-hooks test cover that case. |
| R1-security-R1-SEC-NF-02 | fixed | §5.5 l.813-820, 847, 854; §10 l.1533; §11.6 l.1600; §12.3 l.1773, 1780, 1814, 1845; §12.5 l.1877; §13 l.1919, 1921, 1922, 1926; §18 l.2181 | `txn.OPERATION_CHANGE_IDS` gives each operation's fixed change-id class, and an invalid txid blocks like an open record holding its operation's whole class, so `remove-hooks` and `remove-vfio` still run beside an invalid record of a non-overlapping operation while an unknown operation blocks everything; a refusing remove command names the `--abandon` to run first, and tests cover both directions and that every plan's change ids lie in their class. Round 3, through S-R2-01: no record refuses another's `--abandon`, so the several invalid records that a downgrade leaves are abandoned in turn and the advice never loops; txn and vfio tests abandon two invalid format-2 records one after the other, in both orders, and then run the exits. |
| R1-security-R1-SEC-NF-03 | fixed | §2 l.172; §5.1 l.683; §6.2 l.1051, 1057; §12.3 l.1808; §13 l.1921; §18 l.2179 | Before the initramfs undo touches a kernel it rescans for a busy `dracut` or `kernel-install` and waits at most `vfio.BUILDER_WAIT_SECONDS` (300 s); a builder still running at the deadline leaves that kernel and the later ones `undo-failed` (no restore, no `.tmp` removal, no dracut of its own; exit 7 with manual steps), undo rule 6 removes another build's temp file only when it is older than 60 s, as the apply sweep does (the temp file of the step's own failed call whatever its age, S-R2-02), and a vfio test runs an administrator's in-flight `FakeDracut` during a restore and during a rollback. |
| R1-tests-NF-A | fixed | §12.1 l.1620; §12.3 l.1714; §13 l.1917 | The isolation fixture also sets `subprocess._USE_POSIX_SPAWN` to False, so allowed `sys.executable` children take the guarded fork-exec path on Python 3.13 and later with glibc 2.34 and later while direct `os.posix_spawn` calls still raise, and a fixture self-test runs `[sys.executable, "-c", "pass"]` with the default `close_fds=True` and shows that another argv fails the guard. |
| R1-tests-NF-B | fixed | §2.1 l.218; §12.1 l.1638; §12.3 l.1725; §13 l.1917 | `root` is the first `HOST_TOUCHING_FIELDS` field and `HostEnv.__init__` also raises, while the tripwire is armed, when the root it gets resolves to `/`; the tripwire matrix and the hostrun tests cover a missing `root` and an explicit `/`. |
| R1-tests-NF-C | fixed | §12.1 l.1638; §13 l.1917 | The recording shim also wraps `builtins.open`, `io.open`, `os.listdir`, `os.scandir`, `os.readlink`, `os.getxattr`, the `pwd` and `grp` lookups, `socket.socket`, the `libvirt.open*` functions and `cli.getConnection`, and records imports of `gi`, so every factory is shown to raise before any host access. |
| R1-tests-NF-D | fixed | §4.2 l.562; §5.5 l.845; §5.6 l.874; §6.5 l.1134; §12.3 l.1772-1773, 1787; §13 l.1919; §18 l.2182 | Root readers use the new `store.entries()`, the records plus the journal-only entries (`interrupted` kept, any other state shown as `lost`, the directory winning when both exist), so root and unprivileged `check` and `history` list the same txids after `reconcile()`, and rollback step 1 lets a journal `interrupted` entry take precedence over a missing directory (exit 0); tests compare both views. |
| R1-tests-NF-E | fixed | §11.5 l.1596; §12.6 l.1890; §13 l.1917 | Staging `./bluevm-host` with mode 100755 is a one-time S1 handoff step (`git add --chmod=+x`, or `git update-index --chmod=+x` later), and the gate only runs `git ls-files -s bluevm-host \| grep -q '^100755 '`, printing the fix command on failure, so it never restages the user's work. |
| R1-tests-NF-F | fixed | §4.1 l.510; §12.3 l.1742 | Section 4.1 forbids lenient methods only for the operations an entry's kind denies (listing or reading below a `dir`, reading a `file`, following a `link`) and allows `lstat`, `exists` and `isdir` of `dir` and `file` entries, as section 12.1 and the util tests do. |
| R2-security-S-R2-01 | fixed | §5.5 l.813-820, 847, 850, 854, 856; §5.6 l.901, 919; §10 l.1533; §11.6 l.1600; §12.3 l.1780, 1814; §13 l.1919, 1921; §18 l.2181 | Records store their plan's `change_ids`; `rollback TXID --abandon` of an open, `applied` or invalid record is never refused by another record, and `rollback TXID` of an open record is refused by another open or invalid record only when that record's change ids (for an invalid one, its `OPERATION_CHANGE_IDS` class; `*` for an unknown operation) overlap its own, re-checked under the lock at rollback step 6, so several blocking records are resolved one at a time; txn tests abandon two invalid records in turn, roll back an open exit record beside an invalid record of the other class and abandon that one in both orders, roll back two non-overlapping open records in both orders, and show two overlapping open records refusing each other until one is abandoned. |
| R2-security-S-R2-02 | fixed | §6.2 l.1049, 1057; §12.3 l.1808; §13 l.1921; §18 l.2177 | `InitramfsStep` saves the per-kernel status `applying` before each `dracut` call and `applied` only after it succeeded; undo rule 6 removes the `<image>.tmp` of a kernel it finds `applying` whatever its age, after the builder check and before it writes any other status for that kernel, and keeps the 60 s and record-age guards for every other temp file; a vfio test with `FakeDracut` "leave <image>.tmp" on kernel 2 gives exit 6, no `.tmp` and the start tree, also through a crash at that call and a rollback; the section 18 row is corrected. |
| R2-tests-R2-tests-NF-A | fixed | §3.1 l.273-287, 309; §10 l.1509; §12.1 l.1616; §12.3 l.1728; §13 l.1917 | As root the prologue tries `RLIM_INFINITY` (NOFILE at least 1024) and falls back to the current hard limit, so every soft limit ends equal to its hard one with or without `CAP_SYS_RESOURCE`; the prologue test lowers hard limits only after a probe child shows the capability and asserts in both branches; section 12.1 records that the CI container, with Docker's default capabilities, lacks it. |
| R2-tests-R2-tests-NF-B | fixed | §2.1 l.187; §6.2 l.1049, 1057; §12.2 l.1651, 1669, 1689, 1693, 1703; §12.3 l.1716, 1808-1809; §13 l.1917, 1921 | `FakeClock` (`advance`, `hold`, `release`) continues across `recover(frozen)` with the boottime and monotonic values, and `copytree` keeps mtimes; `FakeDracut` stamps every file it writes from `env.clock()` and `SysfsBuilder.leftover(kver, age_s, now)` stamps `now − age_s`; the age test is the pure `vfio.leftover_stale(mtime, now)`, tested at 59, 60 and 61 s; a fake-time test (in `test_bluevm_vfio.py` since R3-tests-NF-C) sweeps a leftover 61 s old and keeps one 59 s old with the clock held at `FIXED_NOW` and ten years later. |
| R2-tests-R2-tests-NF-C | fixed | §2.1 l.221; §7.3 l.1246; §7.6 l.1335; §12.1 l.1620, 1622, 1629, 1636, 1638; §12.2 l.1683, 1691; §12.3 l.1715, 1833; §12.5 l.1873; §13 l.1917, 1920, 1922 | `bluevm_isolation` owns a per-test violation list: the spawn guard, `FakeRunner` without a `SIMULATORS` handler, a seam without an `ENV_SEAMS` factory and every instance of `RootOnlyRead`, `hostfs.HostAccessForbidden` and the new `qemuhook.HookTripwire` (their `__init__` wrapped by the fixture; a `runpy` copy of the hook through `watch_hook_namespace`) are recorded before they raise; the teardown fails a test with a non-empty list, deliberate provocations use `expect_violations(kind)`, and a self-test shows a step that calls an unregistered tool failing the test although the command exits 6. Since R3-tests-NF-C these tests are in the files of the slices they need: the unregistered-tool test in `tests/test_bluevm_txn.py`, the `HookTripwire` test in `tests/test_bluevm_qemuhook.py` and the hook-copy test in `tests/test_bluevm_hooks.py`, named in the done-whens of S3, S6 and S7 (section 12.3, section 13; R4-tests-NF-07). |

### 19.4 Changes after round 3

The third verification of v3 left four minor findings open, and on 21 December 2026 the owner approved O-W17 of the [wizard design](FASE3-WIZARD.md). The fourth verification judged the O-W17 changes partial and found ten security findings, `R4-S-01` to `R4-S-10`, and eleven testability findings, cited as `R4-tests-NF-01` to `R4-tests-NF-11`; their rows follow the first five, and the O-W17 and R3-tests-NF-C rows are updated in place. One row per item; the rows cite sections, not lines.

| ID | Disposition | Sections | Fix |
|---|---|---|---|
| S-R3-01 | fixed | §4.1 step 4; §4.2 check #9; §6.3; §7.10; §10 point 11; §12.3 hooks; §13 S7; §18 | The ordered SELinux outcomes gain a fifth case: when `hook_exec_access` returns None, `install-hooks` refuses with `selinux-hook-unverified` while `selinux_state()` is `"enforcing"` or `"permissive"`, and gives no SELinux refusal while it is `"disabled"`; check #9 still reports INFO. Two `install-hooks` tests script a None decision, refused with SELinux enforcing and installed with SELinux disabled. |
| R3-tests-NF-A | fixed | §12.3 bootargs; §13 S4; §15 DV-18 | The replacement fixtures of the S4 crash matrix put the replaced `intel_iommu=` token last in every BLS entry, the rescue entry and `GRUB_CMDLINE_LINUX`, and assert it, so a byte-equal `host_tree()` after the rollback is reachable with grubby's append rule. One more fixture puts the token in the middle and checks its rollback with `args_tree()`, a helper of S4's test file that compares the argument lines as token multisets; `host_tree()` does not change. |
| R3-tests-NF-B | fixed | §5.5 rollback step 4; §6.1; §12.3 bootargs; §13 S4 | `preview_undo` decides Remove or Keep for a seeded `/etc/kernel/cmdline` from its tokens with the inverse applied, as undo step 1's grubby call applies it, compared with `seed`, and a seeded file that still exists is never "Already undone". S4 asserts the preview line for an ordinary rollback and for one resumed between undo steps 1 and 2. |
| R3-tests-NF-C | fixed | §1.1; §12.3 fakes, txn, vfio, qemuhook and hooks; §13 ownership and S2, S3, S5, S6, S7 | The self-tests that S3, S5, S6 and S7 added to `tests/test_bluevm_fakes.py` moved to their own test files, together with the `crash_points()` and `reference_host(fresh=False)` tests that needed those slices. The file keeps S1's base tests plus one item each from S2 and S5, which never run in parallel because S5 depends on S2 (R4-tests-NF-06), and the done-whens name the new files. |
| O-W17 | applied (owner decision) | Out of scope; §0 P4-4; §3.6; §4.2 checks #5 and #7; §6.2; §7.7; §7.8; §8; §12.3 vfio and hooks; §13 S5, S7, S11; §14 C to F and I; §15 DV-1, DV-5, DV-19; §16 H-10, H-19; §18 | Wizard slice W0 gives every GPU hostdev `managed='no'`; Phase 4 does not change `profile.py`. libvirt then never detaches or reattaches the GPU and refuses a start while a function is not on vfio-pci ([S] `virhostdev.c`), so early binding is a precondition of every start: check #5 reports a function without a driver and without configuration as ERROR with `setup-vfio`, the guard stays for its clearer message, H-10 records which refusal a start reports, and Phase 6 would revisit `managed` in a versioned profile change. The fourth verification judged this partial; R4-S-01 to R4-S-04 close the gaps it named: check #5 separates a pending restart from early binding that did not take effect, check #7 warns about GPU hostdevs that still say `managed='yes'`, the guard's protection against libvirt's own detach is tied to the order H-10 records, and the checklist gates every VM start on `managed='no'` and vfio-pci. |
| R4-S-01 | fixed | §4.2 check #5; §12.2; §12.3 vfio; §13 S5; §14 C.5; §16 simulator table; §18 | Check #5 calls a restart pending as check #1 does: the newest applied setup-vfio record has `reboot_required` and an `applied_at` after the current boot; without such a record no file time is compared, and the detail says that no record shows when the configuration was written. Otherwise a configured slot whose function is not on vfio-pci is the ERROR "Early binding did not take effect", whose detail names the first cause found (the escape's `module_blacklist=vfio_pci`, a rescue `BOOT_IMAGE=`, the recorded fallback kernel, or as root an image without the configuration) with its advice, else the H-8 diagnostics. S5 tests each state with `SysfsBuilder.cmdline()` and the new `running_kernel()`. Section 19.5 (R5-S-01) replaces the restart-pending rule with the one of section 5.6, which also covers a rolled-back remove-vfio. |
| R4-S-02 | fixed | §0 P4-8; §7.3 steps 7 and 9; §7.7; §8 item 3; §10 point 12; §14 E.7, F.3; §15 DV-4; §16 H-10; §18 | The order of the prepare hook and libvirt's hostdev preparation stays unknown in this design, so no new source fact is claimed. Section 7.7 states that the guard stops libvirt's own detach of a managed PCI device, an `nvme` controller included, only if the hook runs first, and P4-8, DV-4, section 10 point 12 and section 18 say the same. H-10 records the order, and a libvirt-first result removes those claims in a design revision. E.7's test domains say `managed='no'` on every PCI hostdev and `nvme` source. |
| R4-S-03 | fixed | §4.2 check #7; §6.2; §6.5; §7.2; §7.3 step 7; §8 item 2; §12.3 qemuhook and hooks; §13 S6, S7; §18 | `parse_domain` records `managed` for each PCI device, and `domain-guard` warns about every blueVM domain whose PCI device in the GPU slot says `managed='yes'`, whatever driver the card has, with the advice to set `managed='no'`. The plan of remove-vfio and the preview of a setup-vfio rollback name the case. |
| R4-S-04 | fixed | §14 C.6, C.7, D, E.5, E.8, F, I | A gate at the start of part D (`managed='no'` on every GPU hostdev, the RTX on vfio-pci) stops parts D, E and F when it fails, and is repeated after every step that rolls back or removes setup-vfio, once setup-vfio is applied again and the host has restarted. C.7 confirms the binding after its restart, E.5 starts from remove-vfio so that its runs have images to rebuild, and F.3 blacklists the GPU driver that lspci reported. The gate also checks the hook, E.8 names the TXID it rolls back, and F.4 starts with the gate (section 19.5: R5-S-02, R5-tests-F-02, R5-S-03). |
| R4-S-05 | fixed | §14 I; §16 H-19 | Part I starts a transient copy with `managed='yes'` (`virsh create b.xml`), so the persistent definition keeps `managed='no'`, and ends with setup-vfio applied again, a restart, install-hooks and the gate. |
| R4-S-06 | fixed | §4.2 check #7; §12.3 hooks; §13 S7 | Check #7's OK reads "Passes the hook's guard", and its new ERROR "libvirt refuses to start %(name)s until %(bdf)s is on vfio-pci" covers a PCI hostdev or `interface type='hostdev'` that the guard lets through while its function is on another driver or on none. |
| R4-S-07 | fixed | §8; §13 S11; §15 DV-5 | The sentence reads "on neither vfio-pci nor another stub driver libvirt knows", and DV-5 and S11 name ARSITEKTUR's "Konfigurasi VM target" sample. |
| R4-S-08 | fixed | §4.1 step 5 | A None answer no longer means "not verified" for every caller: check #9 reports it as not determinable, and `install-hooks` follows the last outcome of step 4. |
| R4-S-09 | fixed | §12.3 bootargs; §13 S4; §15 DV-18 | DV-18 names every re-added token, replaced or removed, in the order of the inverse `--args`, and the three crash-matrix fixtures hold no `iommu=off`. |
| R4-S-10 | fixed | §5.5 rollback step 4; §6.1; §12.3 bootargs; §13 S4 | The undo decision is part of each preview `Change`: Remove has the action `remove`, Keep and Already undone the action `ensure` with the params `{"undo": "keep"}` or `{"undo": "done"}`, so the JSON preview and the plan digest carry it. S4 checks the fields and that the two digests differ. |
| R4-tests-NF-01 | fixed | §8 item 2; §14 F.4; §16 H-10 | Section 8 item 2 restores the source reading ([S] `virpci.c`) that libvirt leaves a managed function it finds on vfio-pci alone at start and at stop, and part F step 4 checks it with a transient `managed='yes'` copy under early binding; check #7 warns about such domains (R4-S-03). |
| R4-tests-NF-02 | fixed | §7.3 step 9; §12.3 qemuhook; §14 F.3; §16 H-10 | The hook logs every handled operation of a blueVM domain, which an S6 test checks, and F.3 and H-10 record `journalctl -t bluevm-hook` for each refused start: a prepare line shows that the hook ran first, and the message alone shows the order only when a GPU driver and its DRM nodes hold `.0`. |
| R4-tests-NF-03 | fixed | §4.2 check #7; §7.7; §18 | The guard's message is always shown by `check`'s `domain-guard`, and at a start only if the hook runs first; check #7's OK reads "Passes the hook's guard". |
| R4-tests-NF-04 | fixed | §4.2 check #5; §12.3 vfio; §13 S5 | After the restart that applied it, a configuration that did not bind the slot gives the ERROR "Early binding did not take effect" with its cause, never "Restart to apply"; S5 tests it after `simulate_reboot()` (see R4-S-01). |
| R4-tests-NF-05 | fixed | §12.3 bootargs; §15 DV-18 | As R4-S-09. |
| R4-tests-NF-06 | fixed | §1.1; §12.3 fakes; §13 ownership | The section 1.1 row names the S2 and S5 items, and section 13 gives the real reason that `tests/test_bluevm_fakes.py` stays sequential: S5 depends on S2, and no other slice adds to the file. |
| R4-tests-NF-07 | fixed | §19.3 T-NF-05 and R2-tests-R2-tests-NF-C | Both rows say where R3-tests-NF-C moved their tests. |
| R4-tests-NF-08 | fixed | §4.2 check #9; §12.3 hooks | The INFO for an unreadable decision adds the `remove-hooks` line when a blueVM hook is installed and SELinux is not disabled, and S7 tests it. |
| R4-tests-NF-09 | fixed | §6.2; §6.5; §18 | The plan of remove-vfio and the preview of a setup-vfio rollback say that after the restart the GPU goes back to its host driver and blueVM VMs will not start until setup-vfio runs again; section 18 lists both cases. |
| R4-tests-NF-10 | fixed | §15 DV-19; §18 | Until H-9, Host Check shows the `gpu-binding` ERROR without a Fix button, and the user runs `sudo bluevm-host setup-vfio` in a terminal. |
| R4-tests-NF-11 | fixed | §13 S11; §15 DV-5 | Whichever of S11 and wizard slice W6 merges first edits ARSITEKTUR's component row, start-flow steps 4 and 7 and the "Konfigurasi VM target" sample; the other only checks them. |

### 19.5 Changes after round 4

The fifth verification judged the four round-3 items resolved and the O-W17 changes partial, in the security and in the testability review. It found the security findings `R5-S-01` to `R5-S-10` and the testability findings `F-01` to `F-10`, cited as `R5-tests-F-01` to `R5-tests-F-10`; R5-S-01 and R5-tests-F-01, R5-S-02 and R5-tests-F-04, and R5-S-05 and R5-tests-F-02 name the same gaps and share a row. `R5-S-pre` is the gap that the security review noted as older than round 4. The contracts that slice S1 implements did not change: sections 2, 3, 4.3, 4.4, 5.1, 9.1, 11, 12.1 and 12.6, the S1 base of section 12.2, the S1 test files of section 12.3 and the S1 row of section 13.

The sixth verification checked that revision. It judged the rows R5-S-02 (R5-tests-F-04), R5-S-03, R5-S-05 (R5-tests-F-02) and R5-tests-F-03 resolved, and R5-S-01 (R5-tests-F-01), R5-S-04, the O-W17 row and the nits partial. It found the security findings `R6-H-01` to `R6-H-11` and the testability findings `R6-T-01` to `R6-T-11`. The rows it judged partial are updated in place, and the new findings follow the round-4 rows; findings that name the same gap share a row. The S1 contracts listed above again did not change.

| ID | Disposition | Sections | Fix |
|---|---|---|---|
| O-W17 | fixed | §4.2 checks #1, #5 and #7; §5.6; §6.2; §14 D, E.6, E.8, F | The open points of both partial verdicts are closed by the rows R5-S-01 (R5-tests-F-01), R5-S-02 (R5-tests-F-04) and R5-S-03, and, for the testability verdict, R5-tests-F-02 (R5-S-05) and R5-tests-F-03. The order of restart-pending records, which the sixth verification still found open, is closed by the row R6-H-01 (R6-T-01) and its interface by R6-T-02. |
| R5-S-01, R5-tests-F-01 | fixed | §4.2 checks #1 and #5; §5.5 rollback step 8; §5.6; §6.5; §12.3 txn and vfio; §13 S3, S5; §18; §19.4 R4-S-01 | Section 5.6 defines a restart-pending record (`reboot_required`, and its `applied_at` or the new `rolled_back_at` after `btime`), which check #1, the REBOOT column and check #5 share through the S3 functions of the row R6-H-01, so a rolled-back remove-vfio gives "Restart to apply"; check #5 gives an ERROR with `action="rollback"` while a vfio record is open, and the `--abandon` advice while it is invalid (R6-T-05). S3 and S5 test the states as root and unprivileged, the rollback of remove-vfio and two rollbacks out of txid order included. |
| R5-S-02, R5-tests-F-04 | fixed | §14 D gate, D.7, E.6, F.1, F.3; §16 H-10; §19.4 R4-S-04 | E.6 reinstalls the hook and checks `hook` OK, the gate (and so F.1) requires `hook` OK from `sudo bluevm-host check`, and D.7 uses sudo. F.3 records the installed hook before its starts, and H-10 counts only starts made with the hook installed. |
| R5-S-03 | fixed | §14 D gate, F.4; §19.4 R4-S-04 | F.4 starts by repeating the gate (vfio-pci in lspci, `gpu-binding` OK) and stops otherwise, and ends with a restart and the gate when a host driver holds the card after the stop. The gate's repeat rule names these cases, escape, rescue and fallback boots, and `remove-hooks`. |
| R5-S-04 | fixed | §4.2 check #5; §6.2; §12.3 vfio; §13 S5; §14 A.4; §16 H-4 and simulator table; §18; §19.1 SEC-12 | The fallback kernel is never the running kernel, a re-run from another boot keeps the recorded one, and as root setup-vfio refuses `fallback-default` when the default entry is the rescue entry or starts the chosen fallback, and `default-entry-unknown` when it cannot read the default entry (R6-H-02), so the digest still uses world-readable facts only. Check #5's advice fits the default entry (run setup-vfio from a boot of it, remove its blacklist, or make a normal kernel entry the default), and as root it warns about such a default entry. |
| R5-S-05, R5-tests-F-02 | fixed | §14 E.8; §19.4 R4-S-04 | E.8 rolls back the setup-vfio applied at the end of E.5 by the TXID that `history` shows, and states the other outcomes: `rollback --last` picks the install-hooks record of E.6, an older applied setup-vfio exits 8 `later-transaction`, and rolled-back records print "Nothing to do". |
| R5-tests-F-03 | fixed | §5.4; §5.5 rollback step 4; §6.2; §6.5; §12.3 txn and vfio; §13 S3, S5 | The new `Step.undo_notes()` (S3, base: no notes) feeds the notes of a rollback preview; `InitramfsStep.undo_notes()` (S5) returns the two O-W17 notes for a setup-vfio step that created the configuration files and a neutral note for a re-run (R6-H-07), and the remove-vfio planner adds the O-W17 notes to its plan. S3 tests the mechanism, S5 the texts; notes stay outside the digest. |
| R5-S-06 | fixed | §4.2 check #7; §7.3 step 7; §7.7; §12.3 hooks; §14 E.7; §16 H-10 | Check #7's ERROR stays limited to `hostdev` and `interface` elements, and the text says why `nvme` sources are left out: with `managed='no'` libvirt does not detach the controller, but the facts here do not establish which step stops the start of one that a host driver holds; section 7.7, E.7 and H-10 now say the same (R6-H-04). S7 tests that such a source gets no such ERROR. |
| R5-S-07 | fixed | §7.7; §10 point 12; §19.1 SEC-04 | No GUI calls `guard_domain()` in Phase 4. These places name `check`'s `domain-guard` and the wizard's own start gate (wizard design section 4.7), whose replacement by the guard the wizard design lists as later work; section 7.7 no longer says that the GUI resolves volumes (R6-T-08). |
| R5-S-08 | fixed | §7.8; §18 | `gpu-in-use-by-host` drops the freeze clause and points to `bluevm-host check`, whose `gpu-binding` result gives the advice for that boot, such as running setup-vfio or restarting into the default boot entry; the hook cannot read the records or the boot entries. |
| R5-S-09 | fixed | §4.1; §12.3 hostinspect and hooks; §13 S7 | `selinux_state()` returns `"disabled"` only for a missing enforce file and `"enforcing"` for any other read error or content, so `install-hooks` refuses a None decision there with `selinux-hook-unverified`; S2 and S7 test it. |
| R5-S-10 | fixed | §4.2 check #5; §12.3 vfio; §14 C.5; §16 H-9 and simulator table | Check #5 matches the file name after the last `/` of `BOOT_IMAGE=` and marks what GRUB passes as an inference that C.5 and H-9 confirm. The S5 fixture carries the GRUB device prefix, and C.5 records the value, or "vfio-pci, no ERROR" when the RTX is on vfio-pci at that boot. |
| R5-tests-F-05 | fixed | §4.2 check #7; §6.2; §6.5; §14 D gate; §18 | The texts about a VM whose GPU hostdevs say `managed='yes'` say that libvirt can take the card: whether the guard refuses first depends on the order that H-10 records, and without the hook nothing refuses it. |
| R5-tests-F-06 | fixed | §4.2 check #5; §12.3 vfio | The S5 variant removes `/var/lib/bluevm`, which gives the same result as root and unprivileged, and the causes run unprivileged too: the fallback from the journal, and for an image without the configuration the H-8 advice with a line that names `sudo bluevm-host check`. |
| R5-tests-F-07 | fixed | §5.5 rollback step 4; §12.3 bootargs and vfio | A "gone" preview line is a `Change` with the action `ensure` and the params `{"undo": "gone"}`, asserted in the SEC-09 rollback tests of S4 and S5. |
| R5-tests-F-08 | fixed | §19 | The section 19 intro says that the `l.NNN` references of section 19.3 point into the round-3 text and were not renumbered. |
| R5-tests-F-09 | fixed | §12.3 bootargs; §13 S4 | The edited-seed "Keep" case adds a token of a key that the change does not touch. On the `off` → `on` fixture an edit of `intel_iommu=on` back to `intel_iommu=off`, the value `seed` holds, is listed as "Remove" and removed, and an edit to another value is refused with `drift` (R6-T-03). |
| R5-tests-F-10 | fixed | §12.3 hooks; §13 S7 | S7 also refuses a None decision with SELinux permissive (`0` in the enforce file). |
| R5-S-pre | fixed | §4.2 check #9; §12.3 hooks; §13 S7 | Check #9 gives a WARNING for a denial in an enforcing domain when no blueVM hook is installed, saying that `install-hooks` refuses with `selinux-hook-denied`. An unprivileged run, which cannot see the hook, gives that WARNING with a line that names `sudo bluevm-host check` (R6-T-10). |
| R6-H-01, R6-T-01 | fixed | §4.2 checks #1 and #5; §5.6; §6.5; §12.3 txn and vfio; §13 S3, S5; §18 | Records are ordered by their last change (`applied_at`, `rolled_back_at` or `abandoned_at`), never by txid, in the S3 functions `txn.last_change()`, `txn.restart_pending()` and `txn.latest_change()` that check #1, `history` and check #5 call, as root and unprivileged; check #5 leaves `rolled-back` setup-vfio records out, because the rollback of a re-run leaves the configuration in place. S3 tests the order, and S5 the sequence of two rollbacks out of txid order and a rolled-back re-run, which both give "Restart to apply". |
| R6-H-02, R6-T-06 | fixed | §4.2 check #5; §6.2; §12.2 S2; §12.3 hostinspect and vfio; §13 S2, S5; §16 H-4 and simulator table; §18 | As root, setup-vfio refuses with the new code `default-entry-unknown` (exit 8) when it cannot read the default entry, with or without a fallback kernel, and check #5 says that the entry could not be read. S2 lets FakeGrubby's `--default-index` fail for root, and S5 tests the refusal. |
| R6-H-03 | fixed | §1.1; §4.2 check #7; §7.2; §7.3 step 7; §7.7; §12.3 qemuhook and hooks; §13 S6, S7; §18 | The parser records `volume_sources`, and check #7 resolves each through libvirt under the deadline, so a volume on the host disk gets the `domain-guard` ERROR and a volume that cannot be looked up a WARNING; the hook still logs volumes as unchecked. S6 tests the parser, and S7 the check with the test-driver pools of `tests/data/bluevm/hooks/volumes.xml`. |
| R6-H-04 | fixed | §4.2 check #7; §7.7; §14 E.7; §16 H-10 | Check #7, section 7.7 and E.7 now agree: `managed='no'` means no detach [F: 3.1], libvirt refuses an unmanaged PCI hostdev that a host driver holds, and for an `nvme` source the facts do not establish which step stops the start. H-10 lists that case as untested on the reference host. |
| R6-H-05, R6-T-09 | fixed | §4.2 check #5; §5.6; §12.3 txn and vfio | Section 5.6 now gives the true reason why an abandoned record is not restart-pending (blueVM does not know what a manual repair left) and names the checks that read the host instead. Check #5 prints its "restart first" hint when the vfio record that changed the host last is abandoned, and S5 tests it. |
| R6-H-06 | fixed | §4.2 check #5; §5.5 rollback step 2; §12.3 txn and vfio | Unprivileged, check #5's ERROR for an unfinished record carries check #1's lag note and points to `sudo bluevm-host check`. `rollback TXID` on a closed record whose journal entry lags takes the lock and runs `reconcile()` (bookkeeping only) before it prints "Nothing to do". |
| R6-H-07 | fixed | §6.2; §6.5; §12.3 vfio; §13 S5 | `InitramfsStep.undo_notes()` returns the O-W17 notes only when the plan created a configuration file (`config_created`), which its rollback removes, and otherwise a neutral note that points to `check`. S5 tests the rollback preview of a re-run. |
| R6-H-08 | fixed | §14 A.4, C.5; §16 H-4 | A.4 records `GRUB_DEFAULT` and `GRUB_SAVEDEFAULT`, and C.5 checks after its boots that `grubby --default-index` still names the recorded entry, restores it otherwise and records that under H-4. The facts here do not say how GRUB treats these settings, so the design claims nothing about them. |
| R6-H-09 | fixed | §14 D.6 | D.6 starts only a VM without a PCI `hostdev`, and says that only F.4 starts a copy whose GPU hostdevs say `managed='yes'`. |
| R6-H-10, R6-T-04 | fixed | §12.2 S2 and S5 bullets; §12.3 hostinspect and vfio; §13 S2; §16 simulator table | FakeGrubby keeps the default entry in `/.fake/grubby/default` (the newest entry when the file is missing), S2 appends the setter `SysfsBuilder.default_entry()`, and S5's `simulate_reboot` binding rules boot that entry. The S1 base of section 12.2 is unchanged, so whether S1's `simulate_reboot` reads the same file is left to the coordinator. |
| R6-H-11 | fixed | §14 E.6 | E.6 now says "Step 7 of this part". |
| R6-T-02 | fixed | §5.4; §5.5 apply step 7 and rollback step 8; §12.3 txn, bootargs and vfio; §13 S3, S4, S5 | The new class attribute `Step.restart_required` (false in the base, true for `KernelArgsStep` and `InitramfsStep`) defines the `reboot_required` that a rollback stores: true when a step it undid needs a restart. S3, S4 and S5 assert it. |
| R6-T-03 | fixed | §12.3 bootargs; §13 S4 | The Remove case names the edit back to the seed value `intel_iommu=off`, and a new negative case edits the value to `intel_iommu=on,sm_on`, which `rollback` refuses with `drift` (exit 8), the file kept. |
| R6-T-05 | fixed | §4.2 check #5; §12.3 vfio; §13 S5 | Check #5 gives `action="rollback"` only for an open record, and for an invalid one check #1's `--abandon` advice without an action. S5 tests a format-2 setup-vfio record. |
| R6-T-07 | fixed | §4.2 check #5; §12.3 vfio | The default-entry WARNING appears only when the configuration is present, and S5 tests that the unconfigured slot does not get it. |
| R6-T-08 | fixed | §7.7 | Section 7.7 says that `check` resolves volumes (R6-H-03) and that the wizard's start gate refuses every writable disk whose type is not file; "and the GUI" is gone. |
| R6-T-10 | fixed | §4.2 check #9; §12.3 hooks; §13 S7 | See the row R5-S-pre: unprivileged, the denial gives the WARNING with a line that names `sudo bluevm-host check`, and S7 tests it with `/etc/libvirt` unreadable. |
| R6-T-11 | fixed | §13 S5 | The S5 done-when says that the recorded fallback is kept on a re-run from another boot. |

### 19.6 Open after the seventh verification

The seventh verification checked the revision recorded in section 19.5. The security review judged six of its eight items resolved; R5-S-01 (R5-tests-F-01) and the O-W17 row stay partial only through R7-H-01. The testability review judged seven of its eight items resolved; R5-S-04 stays partial only through R7-T-01 to R7-T-03. Both reviews confirmed that the S1 contracts listed in section 19.5 are byte-identical to the frozen copy that slice S1 implements.

The verification found no blocker and no major finding, so the design review ended here (21 December 2026). It found the security findings `R7-H-01` to `R7-H-10` (3 minor, 7 nit) and the testability findings `R7-T-01` to `R7-T-14` (2 minor, 12 nit). They are not fixed in this text yet: the slice in the "Fixed by" column changes the sections it owns, adds the tests, and its verifier checks the row. Rows for the hardware checklist (section 14) are fixed before the owner's hardware run. Findings that name the same gap share a row.

| ID | Severity | Fixed by | Sections | Problem and fix |
|---|---|---|---|---|
| R7-H-01 | minor | S5 | §4.2 check #5; §5.5 rollback steps 7 and 8; §12.3 vfio | A remove-vfio killed during its FileStep phase (or ending restore-failed there) and then rolled back skips the pending InitramfsStep, so step 8 stores `reboot_required` false. Check #5 still lets that record decide: a configured slot that is not active yet gets the ERROR with the H-8 diagnostics instead of "Restart to apply", while check #1 does ask for the restart. Fix: check #5 leaves out a rolled-back record whose `reboot_required` is false, as it leaves out rolled-back setup-vfio records, so the earlier record decides. Test: setup-vfio; remove-vfio with a FaultPlan crash at a HostWriter point of its second FileStep; recover; rollback; then, before `simulate_reboot`, the WARNING "Restart to apply" as root and unprivileged. |
| R7-H-02 | minor | S5 (retention text: S3) | §4.2 check #5; §5.6 retention; §6.2 fallback | With the running kernel never the fallback and with per-kernel backup pruning, this sequence on a host without a rescue entry puts the configuration in every image while check #5 still prints the INFO that K1 keeps the host driver: setup-vfio A from K2 (fallback K1); remove-vfio B; boot K1 and run setup-vfio C; `rollback --last` twice. The root cause is older: as root, check #5 never inspects the recorded fallback image, so a manual `dracut --regenerate-all` gives the same false INFO. Fix: as root, check #5 runs lsinitrd on the recorded fallback image, as the planner does, and gives "No boot entry without early binding remains" when that image holds the configuration; unprivileged, it says that the fallback image was not checked. Optional: retention keeps a remove-vfio backup of a kernel that an applied setup-vfio names as its fallback. Test: the sequence above, without a rescue entry. |
| R7-H-03 | minor | S5, S7, S11; §14 F.3 (done 22 Dec 2026) | §4.2 checks #5 and #7; §7.8; §14 F.3 | No text warns against acting on libvirt's refusal "Unmanaged PCI device ... must be manually detached from the host" with `virsh nodedev-detach`, libvirt's documented remedy [F: 3.1]. That unbinds nouveau while GNOME runs: the runtime detach that D-01 avoids [F: 3.3]. Fix: the detail of check #5's ERRORs and of check #7's "libvirt refuses to start" ERROR adds "Do not detach the card by hand ('virsh nodedev-detach') while the host runs; that is the runtime detach blueVM avoids. Follow the advice above and restart." The S11 guide says the same, and F.3 tells the owner not to act on libvirt's message. |
| R7-T-01 | minor | S5 | §12.2 S5 bullet; §12.3 vfio; §16 simulator table | The default-entry tests that boot through `simulate_reboot` cannot give their stated results with the simulator as defined. A booted entry with `module_blacklist=vfio_pci` still binds the slot to vfio-pci, because the configuration and the image are present. A boot of the `"rescue"` default writes no `BOOT_IMAGE=...vmlinuz-0-rescue-<id>` and has no defined osrelease. Fix (simplest): those two cases write `/proc/cmdline` with `SysfsBuilder.cmdline()` and the function with `SysfsBuilder.pci()` after `simulate_reboot`, as the neighbouring case does. Alternative: define both rules in the S5 bullet and the §16 row (the blacklist keeps the host driver; a rescue boot writes `BOOT_IMAGE=(hd0,gpt2)/vmlinuz-0-rescue-<machine-id>` and the rescue kernel's version). Neither rule changes a fresh reference host. |
| R7-T-02, R7-T-03, R7-H-07 | minor | S2 (producer; done 22 Dec 2026), S5 (consumer) | §4.1 boot_snapshot; §4.2 check #5; §6.2 refusals; §12.2 S2 bullet; §12.3 hostinspect and vfio | `default-entry-unknown` and check #5's `%(reason)s` line rely on "`default_index` None with its reason, section 4.1", but §4.1 defines neither a reason field nor the conditions, and `reasons` is check #3's list of boot-backend codes. Only one of the three conditions (`--default-index` fails) has a fake and a test. Fix: add a field such as `default_error` to `BootSnapshot`: None when the entry was read, "needs root" unprivileged, otherwise the failing call with its stderr or "index N names no entry". List the three conditions, say that check #3 does not read the field, and name it in §6.2 and check #5. Give FakeGrubby a root failure mode for `--info=ALL`, define `--default-index` for a stored default that names no entry, and add S2 `boot_snapshot` cases and S5 refusal cases for both. |
| R7-H-04 | nit | §14 (done 22 Dec 2026) | §14 D.6 | D.6 says that only F.4 starts a copy whose GPU hostdevs say `managed='yes'`, but the option B test of part I does too. Say "only part F step 4, and the option B test of part I". |
| R7-H-05 | nit | §14 (done 22 Dec 2026) | §14 I | Part I says "roll back setup-vfio" without naming the record, and does not check nouveau before its `managed='yes'` start. Before E.8's re-apply, `rollback --last` would pick E.6's install-hooks record. Name the newest applied setup-vfio TXID from `history`, as E.8 does, and check with `lspci -nnk -s 01:00` that nouveau holds function .0 before `virsh create`. |
| R7-H-06 | nit | S5 | §4.2 check #5 | "Unless the default boot entry has the same cause" does not cover a default entry with a different cause. Say "unless the default boot entry has one of these causes; then that entry's advice below replaces the restart advice". |
| R7-H-08 | nit | S5 (§5.6 text: S3) | §5.6 validation; §12.3 vfio | `config_created` is said to be validated on load, but the §5.6 validation list does not include it. Add "config_created of an initramfs step is a boolean" and an S5 case that refuses another value. |
| R7-H-09, R7-T-06 | nit | S5 | §12.3 vfio | The rolled-back re-run test adds a kernel "whose image lacks the configuration (as in the added-after case)", but FakeDracut always builds from the fake configuration, so that case cannot make such an image. Write the image with `SysfsBuilder.kernel(kver)` and drop the parenthetical. |
| R7-H-10 | nit | §14 (done 22 Dec 2026; the owner turned out not to be in the libvirt group) | §14 preamble | Bare `virsh` commands of a non-root user use `qemu:///session`, where the system VM and the domains that `check` reads are invisible. State once that every virsh command runs as `virsh -c qemu:///system` (the owner is in the libvirt group, A.5) or with sudo. |
| R7-T-04 | nit | S5 | §4.2 check #5; §12.3 vfio | Say whether the root line "The default boot entry could not be read" goes into the detail or the advice and in which slot states it appears, and name that state in the test. |
| R7-T-05 | nit | S5 | §18 | The risk row still gives the `rollback` action for every unfinished vfio record and the "will not start" note for every setup-vfio rollback. Update it for R6-T-05 (an invalid record gets the `--abandon` advice and no action) and R6-H-07 (only the rollback of a setup-vfio that created the configuration files). |
| R7-T-07 | nit | S5 | §12.3 vfio | An unprivileged run sees a format-2 record as `invalid` only after `reconcile()` has written that to the journal. Say that the test runs `store.reconcile()`, or a changing command that reaches the lock, before the unprivileged check. |
| R7-T-08 | nit | S3 | §5.6 | Add "ties broken by the later txid" to `latest_change()`, as `restart_pending()` has. |
| R7-T-09 | nit | S3 | §5.6 | Say that a rollback is restart-pending even when no restart came between apply and rollback, that check #1 may then ask for a restart that changes nothing, and that check #5 relies on this. |
| R7-T-10 | nit | S5 | §12.3 vfio | Assert the state "remove-vfio applied": after remove-vfio, check #5 OK and check #1 "Restart to apply remove-vfio"; after the restart, the ERROR with `action="setup-vfio"`; as root and unprivileged. |
| R7-T-11 | nit | S7 | §4.2 check #7; §12.3 hooks | Say that a `LibvirtTimeout` during a volume lookup is reported as §4.4 step 3 describes and that only a `libvirtError` gives the per-volume WARNING. Add an S7 case through the `call_with_deadline` seam (§2.1). |
| R7-T-12 | nit | S3 | §12.3 txn | The two new S3 tests with their own step kinds must patch them into `txn.STEP_KINDS`, as the test operations do for `OPERATION_CHANGE_IDS`. |
| R7-T-13 | nit | S7 | §4.2 check #9 | The unprivileged sentence contradicts itself. Reword it: the `remove-hooks` lines meant for an installed hook go to the INFO and permissive-WARNING outcomes, and a denial in an enforcing domain gives this WARNING, not the ERROR. |
| R7-T-14 | nit | coordinator, after S1 merges (done 21 Dec 2026) | §12.2 S1 base | Align the S1-owned text with what S2 and S5 now use: add `def default_entry(self, kver)   # S2: /.fake/grubby/default` to the SysfsBuilder code block; say that `simulate_reboot` boots the entry that `/.fake/grubby/default` names, or the newest entry when that file is missing; and change "every `applied_at`" to "every `applied_at`, `rolled_back_at` and `abandoned_at`". No S1 test depends on these lines. |

### 19.7 Changes after the review of the hardware checklist

On 22 December 2026 the section 14 rows of section 19.6 were fixed and the checklist was adapted to the reference PC as found. An independent review of that text then found one blocker, five major findings, eight minor ones and nits; `C-n` came in with that change, `P-n` were there before. All are fixed. The reviewer ran nothing on the host; the disk and boot commands of the new text were then run there read-only, and the drill copy of part E was checked against libvirt's schema and its test driver.

| ID | Severity | Sections | Fix |
|---|---|---|---|
| C-1 | blocker | §14 E.7 | The drill domains no longer hold a block disk of the host when they are defined: the whole SSD and the EFI partition only go through the hook. Only the variant with the PCI hostdev is defined, because libvirt itself refuses to start it. |
| C-2 | major | §14 preamble, I | The text no longer claims that no step detaches the card. Part I has a warning, is skipped by default and names what depends on it: nothing. |
| C-3 | major | §14 preamble, E.7 | Fedora's SSD is found from the mounted EFI partition, with a size check. A `by-id` name alone does not show which SSD it is. |
| C-4, C-5 | minor | §14 preamble, E.7 | "Not recognised" does not mean empty. The guard does not protect the 512 GB SSD, and the text no longer says that no unmounted partition exists. |
| C-6 | minor | §14 I | When nouveau does not bind, the part goes on with "Afterwards", so setup-vfio is applied again. |
| C-7, C-8 | minor, nit | §14 | The last address of the sysfs path is the SSD; one chipset USB controller; `virsh -c qemu:///system` in every command. |
| P-1 | major | §14 E | Drill copies hold no `<nvram>`, so nothing can delete the firmware variables of the original VM. |
| P-2 | major | §14 D, F | The VM of parts D to F is named, its disks and PCI devices are part of the gate, and F.2 and F.4 are repeated once Windows and its driver are installed. |
| P-3 | major | §14 C | The rescue entry and the second way in are tried before setup-vfio rebuilds any image. |
| P-4 | minor | §14 before B; §1.3; §11.3; §11.6; §12.3 | blueVM is installed before part B. Checking this showed that the next `dnf upgrade` would have replaced it with Fedora's `virt-manager` 5.1.0-5, hence the epoch. |
| P-5 | minor | §5.1; §14 E.5; §19.1 SEC-03 | A second `setup-vfio` during an orphaned dracut exits 8, not 11; a rollback exits 11. |
| P-6 | minor | §14 E.3 | Two small drill copies replace two real profiles, which do not fit into this PC. |
| P-7, P-8 | minor, nit | §14 C to I | The command that restores the default boot entry, and precise commands and preconditions. C.7 names the TXID, because the step can be postponed. |

The same reviewer then checked the fixes: all 16 findings are closed, and no new blocker or major finding came up, only five minor ones (N-1 to N-5) and four nits. All are applied.

| ID | Severity | Sections | Fix |
|---|---|---|---|
| N-1 | minor | §14 E | The one variant that is defined is defined right after its hook run, before any variant with a disk is written, with commands that show the file is the right one. The check of a drill copy also covers its name and UUID. |
| N-2 | minor | §14 C | The rescue entry counts as proven only while the modules of its kernel are still installed. |
| N-3 | minor | §14 D.6 | The VM that is not a blueVM VM is a drill copy, because the reference PC has no other one in the system instance. |
| N-4 | minor | §14 before B; §11.3 | A later build of the packages has the same number, so it is installed with `dnf reinstall`; dnf's behaviour was tried in a container. |
| N-5 | minor | §14 I | The huge pages of the balanced profile, which the VM uses. |
| N-6 to N-9 | nit | §14 E.5, C.7, D; PROGRESS | A first rollback that already succeeds; which record a postponed C.7 rolls back; the two ISOs that the wizard needs; the repeat of F.2 and F.4 is on the list of open work. |

### 19.8 Changes after the trial of the tools on Fedora 45

On 22 December 2026 the programs that bluevm-host runs were tried on Fedora 45 in disposable containers and virtual machines, not on the reference PC. This section covers what that changed in the merged code of S1 and S2, in their simulators and in the text above; the later slices take their own findings into their sections. The hardware run of section 14 is still to come.

| ID | Severity | Sections | Fix |
|---|---|---|---|
| F45-1 | major | §1.2; §5.1; §12.2; §12.3 fakes, hostrun, setupcheck, util | `restorecon` and `modprobe` are links to `setfiles` and `kmod`, which decide by `argv[0]` what they do. `resolve_tool()` returned the target, whose name the Runner refuses, so neither tool could run. It now checks the target and every directory on the way of the links, and returns the trusted directory plus the tool's own name. The fakes have the links in every host; before, regular files hid the problem. |
| F45-2 | minor | §4.1; §5.1; §12.3; §18 | Only dracut, kernel-install and grubby are `busy`. dnf, dnf5, dnf-3, rpm and yum are in the new list `commands`: rpm holds its lock through all scriptlets, so the lock decides, and Fedora's timer runs a harmless `dnf5 makecache` several times a day. Processes of containers do not count. An update without a terminal fails while the lock is held and does not wait for it, so the note says that, and the advice to run `pkcon quit` is gone. This replaces the lists and the note of S-NF-07 in section 19.3. |
| F45-3 | minor | §4.1; §4.2 #3; §6.1; §12.2; §12.3 hostinspect | `default_index` is set only when GRUB starts that entry, that is, with `GRUB_DEFAULT=saved`; without a stored default it is entry 0, which need not be the newest kernel. `GRUB_SAVEDEFAULT=true` adds a note. A missing `GRUB_ENABLE_BLSCFG` line means that GRUB uses the BLS entries. grubby answers with an empty line, not -1, when the stored default names no entry. |
| F45-4 | nit | §4.1; §12.3 hostinspect | `parse_grubby_info` keeps every `root=` argument. |
| F45-5 | nit | §4.1 | `hook_exec_access` reports `map` in `unneeded` and does not require it. |
| F45-6 | nit | §4.1; §5.1 | `rpm -qf` asks for `%{NAME}\n`, so that the names of two owners stay apart. |
| F45-7 | nit | §2; §4.4 | A libvirt that does not answer in time gets the advice to try again later, not the one to install libvirt: its lists wait while a VM starts with a slow hook. |
| F45-8 | minor | §12.2; §12.3 fakes | The simulators of S1 and S2 answer like the real programs. In the trial FakeGrubby gave the output and the files of the real grubby in 268 of 483 recorded cases; now it does in all of them, and `tests/test_bluevm_tooltranscripts.py` replays 38. The reference host looks like a clean Fedora 45. |
| F45-9 | minor | §4.2 #4; §6.1 | A `GRUB_CMDLINE_LINUX` whose only argument has to go: grubby would leave it empty, and the inverse call adds nothing to an empty value. Check #4 names the grubby command and offers no action. |

The second check of S2, at the same time, had four findings in the texts of setup-iommu and check #4:

| ID | Sections | Fix |
|---|---|---|
| R-01 | §6.1 | Two rows of the planner table say that at least one of the two files must count as a place, as the code does. |
| R-02 | §4.2 #4; §6.1 | The sentence about when check #4 offers setup-iommu leaves out the general refusals `container` and `open-transaction`. |
| R-03 | §4.2 #4 | As root, the detail also names a setting that only boot entries have. |
| R-04 | §4.2 #4; §6.1 | An empty or missing `GRUB_CMDLINE_LINUX` is no place, because grubby leaves it as it is. When an argument was added elsewhere, the detail says that a later grub2-mkconfig writes the boot entries without it, unless `GRUB_CMDLINE_LINUX_DEFAULT` has it. |

The independent review of this slice had four findings:

| ID | Sections | Fix |
|---|---|---|
| V-01 | §4.1; §4.2 #5; §6.2; §12.3 hostinspect and vfio; §13 S2 | When `/etc/default/grub` is why the default entry is not known, the grubby calls that the advice named do not show it. `BootSnapshot.default_advice` has the repair, and check #5 and `default-entry-unknown` give it instead. |
| V-02 | §12.2 | Not changed: a reload of a starting unit exits 0 without effect in `FakeSystemctl`, as systemd drops the job for a unit that it can reload. The unit of the trial for which the call waited cannot be reloaded, so systemd restarts it. The text now says which units the simulator has. |
| V-03 | §2.1; §5.1; §12.3 bootargs | dracut, kernel-install and grubby are programs that work on boot files, not package managers; the log says so too. |
| V-04 | §12.3 setupcheck | Check #4 reads what grub2-mkconfig writes only when it needs that, so an `/etc/default/grub` that cannot be read no longer prints one more warning in every run. |
