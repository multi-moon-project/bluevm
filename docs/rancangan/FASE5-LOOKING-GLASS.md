> **Catatan untuk pembaca (23 Desember 2026).** Ini rancangan teknis Fase 5 blueVM: desktop Windows dari VM tampil di sebuah jendela di Fedora lewat Looking Glass. Isinya ditulis dalam bahasa Inggris karena menjadi spesifikasi langsung untuk kode dan tes.
>
> - **Status:** rancangan versi 3.1, belum diimplementasikan. Status implementasi tiap bagian (L0–L9) dicatat di [PROGRESS](../PROGRESS.md#fase-5-integrasi-looking-glass), bukan di sini.
> - **Review dan uji coba:** rancangan ini sudah empat kali direview. Di antara review ketiga dan keempat, client Looking Glass B7 dan B8-rc1 dibangun dan dijalankan di container Fedora 45, tanpa Windows dan tanpa kartu grafis sungguhan. Versi 3.1 menjawab 17 temuan review keempat; perbaikannya sudah diperiksa ulang oleh pihak lain (23 Desember 2026). Perubahan teks kecil sesudah pemeriksaan itu belum diperiksa lagi. Tanggapan untuk tiap temuan, perubahan sejak versi 2, dan hal yang belum diperiksa siapa pun ada di bagian 19.
> - **Rujukan:** `[F: n.m]` menunjuk ke [fakta platform Fase 5](FASE5-FAKTA-PLATFORM.md). Rancangan [Fase 3](FASE3-WIZARD.md) dan [Fase 4](FASE4-BLUEVM-HOST.md) dirujuk per bagian.
> - **Hardware:** belum ada isi rancangan ini yang dicoba di PC acuan. Hal yang hanya bisa dibuktikan di sana ada di bagian 15.
> - **Keputusan pemilik:** ada di bagian 16. O-L1 (B7), O-L5 (terbuka otomatis), O-L7 (kabel DisplayPort), dan O-L9 (risiko keamanan client B7 diterima, dengan syarat) dijawab pemilik pada 23 Desember 2026. Untuk yang lain berlaku usulannya.

# blueVM Phase 5 design: Looking Glass

Status: **design only**, version 3.1. Nothing in this document is implemented. PROGRESS keeps three separate
words for each item: **implemented**, **passes synthetic tests**, **verified on real hardware**. Section 19
lists what changed and answers every finding.
Date: 2026-12-23. Upstream base: 12909e1ef. Written against commit 8ccae28d8.

In that commit the slices W0 to W4 (Phase 3) and S1 and S2 (Phase 4) exist as code. S3 (transactions), S6 (the
libvirt hook), S8 (hugepages) and W1b (who uses a disk image) have joined main since then (commit c53abf726, the
last fixes of S3 with b883bd920); the names of S3, S6 and S8 here come from their code. W5 (the Setup tab), S4, S5, S7, S9 and S12 are not merged yet,
so names from these can still change. If the finished code uses another name, the L slice follows the code.

How sure a statement is:

- `[F: n.m]` is a fact with its source and confidence in
  [FASE5-FAKTA-PLATFORM.md](FASE5-FAKTA-PLATFORM.md).
- **The trial** means: in December 2026 the clients B7 and B8-rc1 were built from upstream's archives and
  run in throwaway Fedora 45 containers, with GNOME Shell 51.2, a QEMU without Windows, Looking Glass's own
  host program for Linux and a test sender. There were 248 recorded runs of B7 and 180 of B8-rc1. It shows
  how the client behaves. It says nothing about Windows, a real graphics card, speed, or the owner's
  desktop. The transcripts are not in the repository; the numbers that a rule rests on stand here.
- **Inferred** marks a conclusion that nobody has observed.
- **HL-n** marks what must be tried on the reference PC (section 15). Until then it is not a fact.

Conventions:

- Python floor 3.9, ruff and black at 100 columns, lazy `%` arguments in log calls.
- Text in the program is English and goes through `_()` or `ngettext()` with named placeholders.
  The user guide is Indonesian. A URL or a command never stands inside a translatable string; it is
  an argument.
- "The VM screen" is the window of the Looking Glass client. "The console window" is virt-manager's
  own VM window with its SPICE viewer.
- "The emulated display" is the simple graphics card (`vga`) that the profile gives a VM for the
  installation. "Finalised" means that "Finalize..." (Phase 3) has taken it away.

---

## 0. Scope

### In v1

1. Find the Looking Glass client on this computer and its version.
2. **Open VM Screen** ("Buka layar VM" in the ROADMAP): a button in the Setup tab and an item in the
   blueVM menu that start the client with the right arguments for the running VM.
3. Open the VM screen automatically when the VM starts, with a switch per VM to turn that off.
4. One new confirmed host operation, `bluevm-host setup-looking-glass`, that prepares the shared
   memory file so that QEMU and the user can both open it, with SELinux enforcing. It has a rollback.
5. A readiness result for that file in the start gate and in the wizard's "Before the first start"
   list.
6. A message with a next step for every failure the user can meet (section 4.7), shown completely. The step
   must also work when Windows shows no picture at all. For this the Setup tab gets a **Shut Down** button.
7. An Indonesian guide for the two things blueVM does not do itself: building the client on Fedora
   and installing Looking Glass in Windows.
8. A measuring method for frame time and latency that a layperson can carry out.

### Out of scope

- The T0–T5 queue and docs/TEKNIK-DESKTOP.md, which the owner declined. Nothing here hides
  virtualization from the guest: no KVM hidden state, no Hyper-V vendor id, no SMBIOS, CPUID or
  timer changes. `virtinst/bluevm/artifacts.py` is not imported, run or edited.
- blueVM does not download, build, install or update the client or the Windows program, and never
  names a third-party package repository.
- No kernel module, no SELinux policy module, boolean, file-context rule or `chcon`, no change of
  `/etc/libvirt/qemu.conf`, no change of the libvirt hook, no change of the VM profile.
- Every version of Looking Glass but the stable B7. A client of another version is started, and
  blueVM says that it does not know it; nothing more. What B8 would need stands in section 20.
- No viewer of blueVM's own and no embedding of the client's window.
- Remote connections. Looking Glass needs the memory of the computer that runs the VM.

### Later

A second wall around the client, the kernel module kvmfr, B8 (section 20), a check of USB devices in the
start gate, an emulated display that stays after finalisation, another resolution for an existing
VM, a client package made by blueVM, a second keyboard for the VM, two Looking Glass VMs at a time
(section 18).

---

## 1. Decisions at a glance

| # | Decision | Why | Rejected |
|---|---|---|---|
| L-D1 | v1 knows one version, the stable **B7**, on both sides. A client of another version (B8-rc1, a development build) is started too, but blueVM says that it does not know it and does not interpret its log. Client and Windows program always come from the same release. | B7 is the only stable release [F: 1.1]. The two release lines do not work together [F: 1.2]. The client of B8-rc1 builds and runs on Fedora 45 [F: 1.11], but its Windows side is untried here, it has open faults on exactly this kind of host [F: 1.14], and its texts can still change [F: 2.17]. **Against B7:** it does not check what Windows writes into the shared memory; B8-rc1 does [F: 1.15]. That risk is the owner's to accept (O-L9). | B8-rc1 as default: it needs no plug [F: 1.3] and has the checks, but upstream says "Use at your own risk" (O-L1). Both lines at once: twice the rules, texts and tests, for a preview. What B8 needs is ready in section 20. |
| L-D2 | blueVM never installs the client. When it is missing, blueVM says so, points to the guide, and names two ways to use the VM without it. | No Fedora package and no official binary exist [F: 1.4]. Building needs only Fedora's own packages and no root for the build itself [F: 1.7, F: 1.8]. B7 needs `nettle3.10-devel` instead of `nettle-devel` [F: 1.9, F: 1.10]. | Third-party repositories (forbidden). A bundled binary (blueVM would have to maintain it for every Fedora release). A source patch as the first way (harder for a layperson than another package name). |
| L-D3 | The client is found in `~/.local/bin`, `/usr/local/bin`, `/usr/bin`, then in the absolute entries of `PATH`. Its version and options come from `looking-glass-client --help` in a worker, with a limit of 5 seconds, and never when blueVM runs as root. | `--help` prints both and ends before it touches the display, the memory or SPICE [F: 2.1]. | `--version`: it does not exist and would START the client [F: 2.1]. Asking rpm: a self-built client is unknown there. |
| L-D4 | The command is `<client> -f /dev/shm/looking-glass -c <IPv4> -p <port>`, and nothing else: no window option, no `-C` file, no bare boolean. The address must belong to this computer itself (127.0.0.0/8). | `-f`, `-c` and `-p` mean the same in B7 and B8 [F: 2.3]. The port is new at every VM start [F: 3.2]. A display that listens on all interfaces is open to the network [F: 3.2]. Bare booleans toggle [F: 2.2], `-C` overrides the command line [F: 2.4], and `win:autoResize` and `win:fullScreen` have faults in B7 that only B8 repairs [F: 2.5]. The user's own `client.ini` keeps working. | A `client.ini` written by blueVM: it would overwrite the user's choices or be overridden by them. |
| L-D5 | v1 uses the plain shared memory file of libvirt's `<shmem>`. The kernel module kvmfr is not used. | The file works once it is prepared [F: 4.7, F: 4.8]. kvmfr needs its own Secure Boot key, a rebuild for every kernel, raw QEMU arguments and a libvirt setting for ALL VMs [F: 5.1, F: 5.2, F: 5.3]. The price is one CPU copy per frame [F: 5.5], and upstream calls the module "a requirement for a decent experience" on such hosts [F: 5.4]; no figure exists, so it is measured first (L-D19). | kvmfr in v1. Owner decision O-L3. |
| L-D6 | New operation **`bluevm-host setup-looking-glass`**: one tmpfiles.d file in `/usr/local/lib/tmpfiles.d` with two lines, so that systemd makes the file at every boot with owner `qemu`, group `wheel`, mode 0660 and the label `svirt_image_t:s0`; plus the same preparation at once. | libvirt does nothing to the file [F: 4.1]. The file QEMU makes locks the user out [F: 4.2]. The two lines give owner, mode and label without any policy change [F: 4.7, F: 4.8]. | Section 6.6. |
| L-D7 | The libvirt hook does not change. | At boot the file exists before any VM can start [F: 4.9]. The hook stays small and need not be installed again. | Creating the file in the hook's `prepare`: a second writer in a domain whose SELinux rules may change. |
| L-D8 | Access goes to the group `wheel`, not to one user. | It needs no user name: bluevm-host still takes none (FASE4 section 3.3), and `SUDO_UID` stays "recorded, never trusted". Members of `wheel` can become root anyway [F: 4.14], but not silently: sudo asks for a password, while this right lets every program of every member read AND change the picture without asking. On a PC with one administrator that adds little. | The caller's uid; an extra group (needs a new login); the group `kvm` (needs group membership and a new login). Owner decision O-L4. |
| L-D9 | The start gate gets one item, `start-shared-memory`, in Looking Glass mode only. It blocks a start only when the VM would fail, when the name is not a normal file, or when a second running VM uses the same memory. An unprepared file is a warning. When the VM screen would refuse the file of a finalised VM, the warning says that Windows will show no picture. | The VM must stay startable for the Windows installation, where nobody needs Looking Glass. | Blocking without a client or without the preparation. The client is not in the gate at all; the Setup tab shows it. |
| L-D10 | `bluevm-host check` gets no new result. The start gate, the wizard's list and `setup-looking-glass --dry-run` show the state of the file. | The gate knows the VM and reads the real file at every start. | A check result with a "Fix..." button: the same statement in a third place, also for people who never use Looking Glass. |
| L-D11 | "Open VM Screen" is in the Setup tab and in the blueVM menu, for a running Looking Glass VM, also before finalisation. | Both places already belong to blueVM. The step `lg-client` needs it before finalisation. | A button in upstream's VM window: new lines in upstream files. |
| L-D12 | An observer opens the VM screen when it sees a finalised Looking Glass VM go from off to running. Per-VM switch, on by default. | It covers Start, virt-manager's Run and `virsh`, with one code path and no second client. The client waits by itself while Windows boots [F: 2.11]. | Opening from the Start handler: misses every other way to start. A field in the domain record: a personal choice of one user does not belong in the VM. A background service: it would run also when nobody uses blueVM. |
| L-D13 | Before the client starts, blueVM turns off the console's automatic connection for this VM. The console window may stay open and offers its Connect button. | SPICE serves one client, and the newest wins [F: 3.1]. The console connects again by itself [F: 3.4], and the Looking Glass client ends when it loses SPICE [F: 2.13]: an open console window would close the VM screen at once. | Closing the console window; a second SPICE server. |
| L-D14 | The client is an ordinary child process with its own session, a cleaned environment and a log file that is new at every start and limited in size. It survives blueVM. It is never restarted automatically. | It ends by itself when the VM stops and reconnects by itself after a Windows restart [F: 2.13]. A restart loop could fight with the console for SPICE. Windows can make the client log without end [F: 2.16]. | Ending it with blueVM; a supervisor. |
| L-D15 | Messages come from the client's log and the state of the VM, never from the exit code alone. Start errors count only in the part of the log that Windows cannot write, and nothing from the log is shown uncleaned. | 255 is also the normal end after a Windows shutdown, and 0 also means "another program took over" [F: 2.7]. The log tells the cases apart [F: 2.12], but Windows writes part of it [F: 2.16], and blueVM's messages contain commands that a layperson trusts. | Treating 255 as an error. Searching the whole log for errors. |
| L-D16 | The host's keyboard and mouse always stay on the host. The VM gets input through Looking Glass. Other USB devices are added one by one in the VM's details while it is off. This answers O-20 of Phase 4. | Keyboard and mouse work over SPICE with the devices the profile already has [F: 3.8]. Whole USB controllers cannot be passed on this PC [F: 8.4]. If Windows hangs, the keyboard still works in Fedora. | evdev passthrough; passing the only keyboard. Owner decision O-L6. |
| L-D17 | The VM profile does not change. 32 MiB is right for 1920x1080. One Looking Glass VM runs at a time. | [F: 3.6, F: 3.7, F: 3.8, F: 4.18]. The path in /dev/shm is one name for all VMs [F: 4.1]. | A name per VM: needs one tmpfiles line per VM, and a profile change for no gain on this PC. |
| L-D18 | No new checklist steps and no new record version. The texts of `lg-host`, `lg-client`, the display hint and the wizard's `display-lg-prereq` change. `lg-client` needs two things: the status line of the Setup tab and a look at the window. The window alone proves nothing. | The steps exist (FASE3 section 4.5). "The console window stays black" is wrong [F: 3.5]. B7 shows the emulated display by itself while Looking Glass is silent, so before finalisation a VM without Looking Glass looks fine too [F: 2.11]. | A step for the host preparation: the start gate reads the real state, a tick would only repeat what the user believes. |
| L-D19 | Performance is measured with the client's own overlay and a phone camera, with the plain file and the default CPU plan. The result decides what comes next. | The overlay shows new pictures per second and frame times, but not input latency [F: 7.10]. | A measuring tool of blueVM's own. |
| L-D20 | Every next step works without a picture of Windows. Texts that send the user into Windows have a second form for a finalised VM, which first brings the emulated display back. | A finalised VM without Looking Glass has no picture and no console input [F: 3.5, F: 7.8]; "Shut down Windows" or "check in Windows" would lead nowhere. | Keeping the emulated display for good, as upstream does: it changes what Phase 3 finalises, so the owner decides (O-L10). |
| L-D21 | Everything that depends on the version of the client stands in one table per version, `lookingglass.CLIENTS`: the texts of the status, of the start errors and of the end, and extra options of the command. v1 fills it for B7. No other code asks for the version. | In the trial nine of the 22 texts that blueVM looks for were different in B8-rc1, and so were two rules about the end [F: 2.17]. Rules that are data can be tested against recorded logs of each version, and B8 becomes one more table (slice L2c). | Version questions spread over the code. One loose set of texts for all versions: a wrong status is worse than none. |
| L-D22 | Confirmations and errors of Phase 5 appear in blueVM's own dialog, `vmmBlueVMConfirm`: title, full text, and the lines of the log apart from it and closed. | virt-manager's dialogs cut every visible text after 512 characters and hide `details` in a closed box. A next step at the end of a long text would be lost. | `show_err()`, `ok_cancel()` and `warn_chkbox()`. Shorter texts: they would say less than the user needs. |

---

## 2. The acceptance criterion

### 2.1 Which part of the design meets which part

ROADMAP Fase 5: "layar VM tampil di monitor utama (iGPU) lewat Looking Glass, dengan keyboard, mouse,
audio, clipboard, USB/input pilihan, refresh rate yang dituju, dan pemulihan sesudah disconnect
berfungsi. Ukur frame time dan latensi input/display, bukan hanya keberhasilan jendela dibuka."

| Part | How | Slices | Proof |
|---|---|---|---|
| Windows on the main monitor | client, shared memory file, button | L0 to L5 | HL-1, HL-2, HL-3, HL-5 |
| Keyboard, mouse | SPICE input of the profile; ScrLk captures | profile exists; L5, L8 | HL-8 |
| Sound | `ich9` over SPICE | profile exists; L8 | HL-9 |
| Clipboard | SPICE agent from the virtio-win guest tools | profile exists; L8 | HL-9 |
| Chosen USB devices | one device at a time, start gate item `start-usb` | exists; L8 | HL-10 |
| Target refresh rate | display mode in Windows; plug or second cable | L8 | HL-6 |
| Recovery after a disconnect | section 7.6 | L2b, L5 | HL-7 |
| Opens automatically, can be switched off | observer and switch | L6 | HL-7 |
| Size from the resolution | `profile.looking_glass_shmem_mib()` and the wizard's `LG_RESOLUTIONS` exist; the gate compares the real file | L1, L4 | HL-3 |
| Frame time and latency | section 2.3 | L8, L9 | HL-11, HL-12 |

### 2.2 What the owner does, in order

1. **Answer O-L9 (section 16):** may the client B7 be used with this Windows? (Done on 2026-12-23 for the
   reference PC: yes, under two rules.) The answer comes first, because
   "Open VM Screen" can already be needed in step 6. With "no": do not press "Open VM Screen", do not
   finalise the VM, and remove the client if it is already built (section 8.2). Windows then stays usable in
   the console window (section 8.3).
2. Build the client once and try its window (section 8.2). This needs neither a VM nor VFIO (HL-1).
3. Run `sudo bluevm-host setup-looking-glass` once, while no VM runs (section 6).
4. Only after VFIO is ready (Phase 4): connect the second cable of the monitor, or a dummy plug, to
   the NVIDIA card (O-L7).
5. Create the VM with the wizard and install Windows with the console window (Phase 3).
6. In Windows: guest tools, NVIDIA driver, the second display, Looking Glass (section 9).
7. Press "Open VM Screen". Tick `lg-client` only when the Setup tab says that the VM screen shows Windows and
   the window really does. Go on with the checklist and finalise the VM.
8. From then on the VM screen opens by itself at each start, as long as a blueVM window is open.

### 2.3 Measuring

Everything is written down by hand, because the client saves nothing [F: 7.10].

1. **Conditions.** Windows shows 1920x1080 at the highest rate it offers, because new pictures follow
   that rate [F: 6.5]; HDR off; the VM screen in full screen (ScrLk+F). The content must move all the
   time: a still desktop delivers no new pictures.
2. **New pictures.** ScrLk+D, then note `UPS` and `FPS` ten times within a minute. Do this before step 3,
   because the graphs cover the numbers.
3. **Frame time.** ScrLk+T, then five screenshots of the graphs. In B7 they cover only the last
   1.8 seconds [F: 7.10].
4. **Three loads:** a light 3D scene that is known to run faster than the rate of Windows; the same scene
   with a browser open in Fedora; a game that uses the GPU fully. For each, also note the frame rate that
   the scene or game itself reports.
5. **Latency.** Film mouse and screen together with a phone in slow motion (240 pictures per second),
   ten clicks, and count the pictures between click and reaction. Then switch the monitor's input to the
   NVIDIA card and do the same, so that only the way of the picture differs. Whether the mouse stays
   captured in the VM screen then has to be tried first, because Fedora may lose its only display at that
   moment (HL-12). If it does not, a second mouse that belongs to the VM (HL-10) can serve both
   measurements; without one, or without such a phone, the result is recorded as "not measured", never as
   "fine".
6. **Reading the result.** `UPS` counts new pictures, so it can never be higher than what the scene
   itself produces. The plain file is good enough when, with the light scene, `UPS` stays at 90 % or more
   of the smaller of two numbers, the rate set in Windows and the frame rate of the scene, and the owner
   sees no stutter. The heavy game does not count for `UPS`; it is judged by frame times and stutter
   only. If the result is not good enough: first a lower rate in Windows, then the next steps of
   section 18, the kernel module last (O-L3).

---

## 3. Files

### New

| Path | Kind | Slice | Purpose |
|---|---|---|---|
| `virtinst/bluevm/lgshm.py` | GTK-free; standard library, `hostfs` and `hostinspect` only | L1 | Facts and state of `/dev/shm/looking-glass`, and the constants that more than one module needs |
| `tests/test_bluevm_lgshm.py` | test | L1 | Every state, no content is read |
| `virtinst/bluevm/lookingglass.py` | GTK-free | L2a, then L2b, later L2c | Client, version, command, start, end; then status, messages, rule for opening automatically. It holds the one table per known version |
| `tests/test_bluevm_lookingglass.py` | test | L2a, then L2b, later L2c | |
| `tests/data/bluevm/lookingglass/` | test data | L2a, L2b, later L2c | Recorded output of the real clients from the trial (section 11.6). L9 adds logs of a real session |
| `virtinst/bluevm/lgsetup.py` | GTK-free | L3 | Plan, step and check of `setup-looking-glass` |
| `tests/test_bluevm_lgsetup.py` | test | L3 | |
| `virtManager/bluevm/screen.py` | GTK | L5 | `vmmBlueVMScreen`: opens, watches and explains the client |
| `tests/test_bluevm_screen_ui.py` | test | L5 | |
| `virtManager/bluevm/autoopen.py` | GTK | L6 | The observer |
| `tests/test_bluevm_autoopen_ui.py` | test | L6 | |
| `docs/PANDUAN-LOOKING-GLASS.md` | user guide, Indonesian | L8 | Sections 8 and 9 for the owner |

Two GTK-free modules instead of one, because the root process of `bluevm-host` imports `lgshm.py`. It
must not import code that starts programs of the user.

### Changed

| Path | Slice | Change |
|---|---|---|
| `virtinst/bluevm/hostfs.py`, `tests/test_bluevm_util.py` | L1 | Two read methods: `getxattr(hostpath, name)`, strict, which does not follow a symlink in the last name, and `may_open(hostpath, mode)`, which is `os.access()` and opens nothing. The constructor gets an optional `getxattr=`, like `hostwrite.SELinuxLabeler`, so that tests can give labels without SELinux. The existing `check_access()` is something else: the test-only deny set |
| `tests/bluevm_fakes.py`, `tests/test_bluevm_hostrun.py` | L1 | `HostAccessRecorder` refuses `os.access` too; it refuses `os.getxattr` already. One more line in the list of `..._recorder_covers` |
| `virtinst/bluevm/provisioning.py`, `tests/test_bluevm_provisioning.py` | L2a, later L4 | L2a: `has_emulated_display()` (section 4.1). L4: gate item, two actions, `shut_down()` and its confirmation, texts |
| `tests/test_bluevm_setup_ui.py`, `tests/test_bluevm_wizard.py` | L4 | The texts, actions and gate items that these tests pin and L4 changes. L5 takes the first file over |
| `virtinst/bluevm/hostrun.py`, `hostwrite.py`, `txn.py`, `hostclient.py`, `hostcli.py`, `setupcheck.py` | L3 | Closed lists of section 13.2, the exact rule for `systemd-tmpfiles`, and the lookup `SystemNSS.user_by_name()` |
| `data/bluevm/org.bluevm.host.policy.in` | L3 | Tenth action |
| `tests/bluevm_fakes.py` and the pinned lists in the Phase 4 tests, named in section 13.2 | L3 | Section 11.3 |
| `virtManager/bluevm/wizard.py`, `tests/test_bluevm_wizard_ui.py` | L5 | `vmmBlueVMConfirm` gets `show_error()` (section 7.3) |
| `virtManager/bluevm/setup.py`, `ui/bluevm-setup.ui`, `virtManager/bluevm/menu.py` | L5, later L6 | Buttons, status, menu item; then the switch and the start of the observer |
| `ui/bluevm-wizard.ui` | L5 | Text of `display-lg-prereq` |
| `tests/bluevm_gtkstub.py`, `tests/test_bluevm_gtkguard.py`, `tests/test_bluevm_setup_ui.py`, `tests/test_bluevm_ui.py` | L5, later L6 | Worker registry, stand-ins, menu count, the observer |
| `data/org.virt-manager.virt-manager.gschema.xml` | L6 | One block marked `<!-- blueVM: -->` with the key `bluevm-open-screen`. The only upstream file that gets a new block |
| `virtinst/bluevm/meson.build`, `virtManager/bluevm/meson.build`, `po/POTFILES` | L1 to L6 | One sorted line per new module; in `POTFILES` only for a module with texts for the user, which `lgshm.py` is not |
| `virt-manager.spec.in`, `tests/test_bluevm_registration.py` | L8 | One `%doc` line for the guide, inside blueVM's existing block, and its check [F: 8.5] |
| `docs/ARSITEKTUR.md`, `docs/ROADMAP.md`, `docs/PROGRESS.md`, `docs/BLUEVM-HOST.md`, `docs/PANDUAN-WIZARD.md` | L8 | Sections 13.3 and 14 |

L2c is not part of v1. Which of these files it changes again stands in section 12.

---

## 4. Pure model

All functions here are GTK-free. Functions marked "worker" may block and are called only from a worker
thread, through the module attribute (FASE3 section 5.2).

### 4.1 Constants and types

```python
# virtinst/bluevm/lgshm.py
SHM_PATH = "/dev/shm/looking-glass"        # a test compares it with profile.LOOKING_GLASS_SHMEM_NAME
SHM_MODE = 0o660
SHM_USER, SHM_GROUP = "qemu", "wheel"
SHM_LABEL = "system_u:object_r:svirt_image_t:s0"
LABELS_QEMU_CANNOT_OPEN = ("tmpfs_t", "user_tmp_t")
SETUP_COMMAND = "sudo bluevm-host setup-looking-glass"
KNOWN_VERSION = "B7"       # the version that the guide builds and the texts recommend; here, because
                           # provisioning.py needs it too. A test checks that CLIENTS below has it

class ShmFacts:    # exists, is_regular, nlink, uid, gid, mode, size, label, has_acl,
                   # user_rw (this user can open it for reading and writing), enforcing, error
class ShmIds:      # file_uid, file_gid: the user qemu and the group wheel; qemu_uid, qemu_gids: the
                   # account libvirt runs QEMU with (None when unknown); user_uid: this user
def read_shm_facts(hostfs) -> ShmFacts                                              # worker
def local_ids(qemu_label) -> ShmIds                                                 # worker
def shm_state(facts, needed_bytes, ids) -> str
def is_prepared(facts, file_uid, file_gid) -> bool      # exactly what section 6 makes
def others_can_see(facts) -> bool                       # others may read it, and this user can write it
def owner_name(uid) -> str                              # the account's name, else its number   # worker

# virtinst/bluevm/provisioning.py
def has_emulated_display(guest) -> bool    # a video device with another model than "none"

# virtinst/bluevm/lookingglass.py
CLIENT_NAME = "looking-glass-client"
GUIDE_NAME = "PANDUAN-LOOKING-GLASS.md"    # its path is an argument of messages, never inside a string
PROBE_TIMEOUT = 5                          # seconds
START_LIMIT = 15                           # seconds that the VM's display server may say nothing at the start
NO_PICTURE_LIMIT = 10                      # seconds until `no-picture` names the next step
WAITING_LIMIT = 120                        # seconds until `starting`, `waiting` and `reconnecting` do
QUICK_END = 5                              # seconds; section 4.6, rule 3
LOG_NAME = "looking-glass.log"
LOG_LIMIT = 64 << 20                       # bytes the client may write into its log
LOG_PART = 64 << 10                        # bytes blueVM reads from the start and from the end of it
LOG_LINES = 40                             # lines of the log under "Details"
QUOTE_LIMIT = 200                          # characters of one quoted line

class ClientRules:   # what blueVM knows about one version of the client; fields in section 4.6
CLIENTS = {"B7": ClientRules(...)}         # the only place that knows versions (L-D21)

class ClientInfo:    # path, version, rules (from CLIENTS; None for an unknown version), error, detail,
                     # config_path
class Endpoint:      # address, port
class Session:       # process, client, vm_name, log_path, started, way, stop_requested, silent
class ScreenStatus:  # code, picture_seen
class ScreenExit:    # returncode, seconds, log_start, log_end, vm_state, vm_crashed
class ScreenError(provisioning.ActionError):       # code, title, text, log_lines, log_path
def picture_way(guest, record_state) -> str | None # how to see Windows without the VM screen: section 4.7
def message(code, client=None, way=None, automatic=False, **parts) -> ScreenError   # section 4.7
def already_open_question() -> provisioning.Confirmation                             # section 4.7
def guide_path() -> str    # the guide on THIS computer: docs/ of a source checkout, else the package's copy
def quote(line) -> str     # hostrun.printable() of one line, at most QUOTE_LIMIT characters
```

- **`ScreenError` carries its three parts by name:** `title`, `text` (what happened and what to do next) and
  `log_lines` (what the client printed). `.message` is the title and `.details` is the text, so code that
  knows only `ActionError` never shows a line of the log as blueVM's own words.
- **Which XML counts.** `has_emulated_display()` gets the live XML while the VM runs, else the stored one.
  `open_screen()` works out `way` once from the live XML and keeps it in the `Session`: "Finalize..." and
  "Restore Setup Display..." need the VM off, so it cannot change while a client runs. `vm_name` is the name
  in the same XML. `vm-crashed` (section 4.7) needs it, and `explain_exit()` gets no other source for it.
- `ShmFacts.enforcing` is `hostinspect.selinux_state(hostfs) == "enforcing"`. That function counts a state
  that it cannot read as enforcing.
- The package's copy of the guide is `/usr/share/doc/virt-manager-common/PANDUAN-LOOKING-GLASS.md`. The RPM
  contains no `docs/` folder today, so without L8's line in the spec file every message that names the guide
  would lead nowhere [F: 8.5].

### 4.2 The client and its version

`find_client(environ, access=os.access)` returns the first regular, executable file in the order of
L-D3. Relative and empty `PATH` entries are ignored.

`probe_client(path, popen=None, environ=None)` (worker) runs `[path, "--help"]` with stdin and stdout
on `/dev/null`, reads at most 1 MiB of stderr, waits at most `PROBE_TIMEOUT` seconds and ends its own child
after that, with all that it has started. (B7 answered within 0.1 s.) The child gets the environment of
section 4.5, the folder `/` and a session of its own. The exit code is ignored: 255 is normal [F: 2.1]. The
output is decoded as UTF-8 with `errors="replace"`, because the client repeats bytes of a damaged settings
file. The first row that applies counts:

| Output | Result |
|---|---|
| None, because the system refuses to start the file (`OSError`), for example a program for another kind of processor | `error` = `client-broken`, `detail` = the text of that error |
| No answer in time | `error` = `client-broken`, `detail` = "no answer within 5 seconds" |
| No line that ends with `Looking Glass (<version>)`, for example `error while loading shared libraries: ...` | `error` = `client-broken`, `detail` = the first line that is not empty, or "it printed nothing" |
| A line with `Expected to be a directory: <path>` | `error` = `bad-config`, `detail` = that line, `config_path` = this path |
| A line with `Syntax error on line` | `error` = `bad-config`, `detail` = that line, `config_path` = the path in the last `Loading config from:` line [F: 2.4] |
| No option table, and the last line is `Loading config from: <path>` | `error` = `bad-config`, `detail` = "the client cannot read its settings", `config_path` = this path |
| No option table for another reason | `error` = `client-broken`, `detail` = the last line |
| An option table that lacks one of `-f`, `-c` and `-p` | `error` = `client-unknown` |
| Everything else | no error |

- `version` is the text in the brackets of the first line that ends with `Looking Glass (<version>)`. "Ends
  with" is needed, because the table holds the window title `Looking Glass (client)` in the middle of a line.
- `rules` is `CLIENTS.get(version)`. Only `B7` itself is known. Any other text, for example `B8-rc1` or
  `B7-895-432f4a0c`, is an unknown version [F: 1.13].
- A row of the option table is a line whose first cell is `<module>:<name>`; its second cell is the short
  option.

`detect_client(environ=None, popen=None)` (worker) combines both:

- When blueVM runs as root it returns `error` = `root` and starts nothing. The search begins in the
  user's own folder, and root must not run a file that every program of the user can replace.
- Without any file: `error` = `no-client`.
- A result without an error is kept until path, device, inode, size or time of the file change. A result
  WITH an error is never kept: the repair can lie outside the file, for example in the user's
  `client.ini` or in a library package.

Side effect, stated in the guide: the client makes two empty folders in the user's home when it is
asked for help [F: 2.1].

### 4.3 State of the shared memory file

`read_shm_facts()` uses `HostFS.lstat()`, `getxattr()` for the label and the ACL, and `may_open()`. It never
opens the file, so no picture is read, and it needs no root [F: 4.16].

`shm_state()` returns the first row that applies:

| State | Condition | What it means |
|---|---|---|
| `missing` | no such file | QEMU will make its own, which the client cannot open [F: 4.2] |
| `unknown` | reading failed | cannot tell |
| `not-a-file` | a link, a folder, a device, or more than one name (`nlink`) | the VM fails or writes elsewhere |
| `bad-label` | SELinux enforcing and the type is in `LABELS_QEMU_CANNOT_OPEN` | the VM does not start [F: 4.6] |
| `too-small` | `0 < size < needed_bytes` | the VM does not start [F: 4.4] |
| `no-qemu` | QEMU's account is known, the file has no ACL, and the rights that count for QEMU are not `rw`: the owner's if QEMU is the owner, else the group's if QEMU is in that group, else those of others | the VM does not start |
| `prepared` | `is_prepared()`, and this user can open the file for reading and writing, which the client needs [F: 4.5] | everything is ready |
| `no-user` | `is_prepared()`, but this user cannot open the file | the user is no administrator |
| `foreign` | the owner is neither root, nor `qemu`, nor QEMU's account, nor this user | another account could see and change the picture, so blueVM does not open the VM screen with it |
| `unprepared` | everything else | the file that QEMU made, or one made by hand |

- **`is_prepared()` is a positive list:** a regular file with one name, owner `qemu`, group `wheel`, mode
  exactly 0660, no ACL, and exactly the label `SHM_LABEL`. Its size is no part of it. Only what section 6
  makes counts as ready; everything unusual falls into a warning.
- The size needed is the `<size>` of the VM's own shmem device, so an edited VM is judged by its real
  value. A larger file is fine [F: 4.4].
- `local_ids()` looks up `qemu` and `wheel`. QEMU's account comes from libvirt's capabilities
  (`conn.caps.host.get_qemu_baselabel()`), its further groups from `os.getgrouplist()`, as libvirt itself
  does it [F: 4.14]. When it is unknown, `no-qemu` is never returned. A libvirt that runs QEMU as another
  user than `qemu` is not supported in v1.
- `bluevm-host` uses only `read_shm_facts()` and `is_prepared()`. It takes `qemu` and `wheel` from the
  name service, the same names that stand in the tmpfiles.d line (section 6.1).

### 4.4 The SPICE address

`spice_endpoint(live_guest)` reads the first `<graphics type='spice'>` of the LIVE XML, because the
port exists only there [F: 3.2].

- Address: the first `listen` address; an empty one means `127.0.0.1`. It and every other listen address of
  this display must be a numeric IPv4 address in 127.0.0.0/8 [F: 3.3]. `0.0.0.0` and every other address are
  refused, although the client could connect: such a display is open to the network, and blueVM must not help
  to keep it that way [F: 3.2].
- Port: 1 to 65535.
- Everything else raises `spice-settings` with the reason: no SPICE display, a listen address outside this
  computer, no port for unencrypted connections, a socket file, a host name or an IPv6 address. A host name
  would even be dangerous: the client silently takes it for this computer [F: 3.3].

### 4.5 The launch command

`build_argv(client, endpoint)` gives, for the reference PC:

```
/home/<user>/.local/bin/looking-glass-client -f /dev/shm/looking-glass -c 127.0.0.1 -p 5900
```

- `-f` is always given, so a `/dev/kvmfr0` of another program is never used by accident [F: 2.3].
- After these three options follow the `extra_args` of the version's rules (section 4.6). B7 has none, and a
  client of an unknown version gets none.
- Nothing from the VM's name, the user's files or the network enters the command, only the validated
  address and port.
- The window's id is left alone, so GNOME finds the installed `.desktop` file for its name, icon and the
  stored answer about shortcuts [F: 6.3, F: 6.4].
- `client_environ(environ)` is the caller's environment without `GSETTINGS_SCHEMA_DIR` and
  `SSH_ASKPASS_REQUIRE` [F: 8.2]. `WAYLAND_DISPLAY` and `XDG_RUNTIME_DIR` stay; the client needs
  them [F: 2.10].

### 4.6 Start, status and end

```python
def open_screen(conn, dom, log_path, *, automatic=False,
                hostfs=None, environ=None, popen=None) -> Session                           # worker  (L2a)
def stop_session(session) -> bool                                                           # worker  (L2a)
def wait_session(session, dom) -> ScreenExit                                                # worker  (L2b)
def session_status(log_path, previous=None) -> ScreenStatus                                 # worker  (L2b)
def status_text(session, status, seconds) -> str                                                      # (L2b)
def explain_exit(session, ended) -> ScreenError | None                                                # (L2b)
```

`lookingglass.py` imports `provisioning.py` (`ActionError`, `Confirmation`, `display_mode`,
`has_emulated_display`), never the other way round. So the one function that both the start gate and the menu
need, `running_looking_glass_vms(conn)`, lives in `provisioning.py` (L4). `provisioning.py` itself imports only
`lgshm.py`.

**`open_screen()`** checks in this order and raises `ScreenError` at the first problem: not root;
local system connection; the VM is active; the blueVM marker and Looking Glass mode
(`provisioning.display_mode`); the client; the SPICE address; the memory file. The file stops the
launch in these cases only: `missing`; `no-user`; `not-a-file`, an owner that makes a file `foreign`, also when
`shm_state()` names an earlier state, or this user cannot open it; its size is 0 while the VM runs, which means
that the VM still uses an older file. The setup record stops nothing, because only `way` needs it: libvirt
refuses to read the one of a VM that was undefined while it runs, and that VM gets a VM screen too. Then it
starts the client:

- `popen(argv, stdin=DEVNULL, stdout=log, stderr=STDOUT, env=..., cwd="/", start_new_session=True,
  close_fds=True, restore_signals=False)`, never a shell. The default looks up `subprocess.Popen` at call
  time and raises while the test tripwire is armed.
- **A new log at every launch.** The log is `looking-glass.log` in the VM's cache folder
  (`vmmDomain.get_cache_dir()`). The old name is removed, then the file is made with
  `O_CREAT|O_EXCL|O_NOFOLLOW`, mode 0600. A client that still runs from before a restart of blueVM keeps
  its own, deleted file, so its last lines never appear in the new log.
- **A limited log.** Right after the start, `resource.prlimit()` sets the largest file that the client may
  write to `LOG_LIMIT`. Windows can make the client log without end [F: 2.16], and on the reference PC the
  log shares its file system with Fedora and the VM's disk [F: 8.1]. Python ignores the signal that this
  limit sends; with `restore_signals=False` the client inherits that. In the trial a flood of lines then
  filled the log to exactly 64 MiB in 11 seconds, and the client went on; with the signal's normal effect it
  was killed. Nothing new reaches a full log, so the status can no longer change. The rules below expect that
  its end holds only the flood. When the limit cannot be set, blueVM ends the client at once and raises
  `cannot-start` with the path of the log. A lower limit that the desktop has set stays.
- The limit counts for every file that the client writes, also for the picture buffer of its window when no
  graphics card draws it: width x height x 4 bytes. With a limit of 1 MiB B7 crashed. 64 MiB is enough up to
  16.7 million pixels, two monitors with 3840x2160.

**`stop_session()`** ends only the child that this blueVM started: SIGTERM, five seconds, a second
SIGTERM, which the client treats as "at once" [F: 2.14], five seconds, then False. In the trial one signal
ended a waiting client within 0.12 s and one with a picture within 0.65 s. The second signal is needed for a
client that waits for a silent SPICE server: there the first one only writes a line.

#### The rules of one version

blueVM reads at most `LOG_PART` bytes from the start of a log, its **first part**, and at most `LOG_PART` bytes
from its end, its **last part**. In a short log the two overlap: a rule that looks in both takes them as one
text in which no line stands twice. The client itself says in its first line which version it is,
`... | main | Looking Glass (B7)`, before it reads anything from Windows. The first line that ends with
`Looking Glass (<version>)` therefore decides which `ClientRules` apply, also for the log of an earlier VM
screen.

| Field of `ClientRules` | Value for B7 [F: 2.6 to F: 2.12] | Used by |
|---|---|---|
| `extra_args` | none | section 4.5 |
| `connecting` | `Connecting to socket` | start limit, rule 4 |
| `status` | the texts of the status table below | status |
| `start_end` | `Guest Information:`, `Expected KVMFR version` | status, start limit, end of the start part (rule 4), rule 6 |
| `start_errors` | the rows of the start errors below, in that order | rule 4 |
| `server_ended` | the message `Shutdown`; `failed to process spice messages` | rule 5 |
| `gave_up` | `Failed: LGMP_`, `Unsupported frameType`, `renderer failed to configure format`, `renderer on frame returned failure`, `bytes for cursor`, `DMA buffer for`; each only in an error line of the client's own `main.c`, so in a line with `[E]` and `main.c:` | rule 6 |
| `closed` | the message `Disconnected` | rule 6 |

- The log is decoded as UTF-8 with `errors="replace"`.
- blueVM looks for a text **inside** a line and never compares whole lines: lines of two threads can run into
  each other (seen in 2 of 248 runs), and libraries write lines in another form.
- `Shutdown` and `Disconnected` are the whole message of their line. They are looked for together with the
  bar in front of a message (`| Shutdown`, with any number of spaces between), so that a word inside another
  message does not count. They need not end the line, because another thread can write behind them.
- The matched texts do not depend on the language of the desktop [F: 2.9].

#### Status

**`session_status()`** looks at both parts of the log. The first row that applies decides:

| # | What the log shows | Code |
|---|---|---|
| 1 | there is no log yet, it cannot be read, or it has no line with a version | the code of `previous`, else `starting` |
| 2 | the version is not in `CLIENTS` | `unknown` |
| 3 | the last part has a line of the status table below | the code of the last such line |
| 4 | the code of `previous` is another one than `starting` and `unknown` | it stays |
| 5 | the first part has a line of the status table | the code of the last such line |
| 6 | the first part has a text of `start_end` | `unknown` |
| 7 | nothing of all this | `starting` |

- `previous` is what this function returned for the same VM screen before. `picture_seen` is True when one of
  the two parts has a `Format:` line or `previous` says so; for a version that blueVM does not know it is
  False. The confirmation of "Finalize..." uses it (section 5.3).
- Rows 4 to 6 are for a log in which more than 64 KiB stand behind the last line of the status table. In the
  trial at most 1,797 bytes stood there, except in the runs that made a flood on purpose. A broken or hostile
  Windows can do it with 612 lines about unknown records [F: 2.16]. When Looking Glass already runs, such a
  flood can even begin before the first line of the status table.

The status table. Its first two rows have no line of their own:

| Last matching line of the log | Code | Text in the Setup tab (`status_text()`) |
|---|---|---|
| row 1 or 7 | `starting` | "The VM screen is starting." |
| row 2 or 6 | `unknown` | For a version that blueVM does not know (`session.client.rules` is None): "The VM screen is open. blueVM does not know Looking Glass %(version)s and cannot say what it shows." Otherwise: "The VM screen is open. Its log does not say what it shows." |
| `Waiting for the host application to start...` | `waiting` | With an emulated display: "The VM screen shows the emulated display until Looking Glass in Windows answers. To use the mouse there, click OK in both boxes and press ScrLk. When GNOME asks, choose Allow and press ScrLk again." Without: "The VM screen waits for Looking Glass in Windows. This is normal while Windows starts. The boxes in the window close by themselves." |
| `Starting session` | `no-picture` | "Looking Glass in Windows answers, but sends no picture yet." |
| `Format:` | `connected` | "Windows sends its picture to the VM screen (Looking Glass %(version)s). ScrLk, or the key you chose, captures the keyboard and mouse and releases them again." With an emulated display also: "ScrLk+V switches between this picture and the emulated display." |
| `Format:`, and `IVSHMEM too small, screen truncated` came after the `Format:` line before it | `too-small` | title and text of `memory-too-small` |
| `Waiting for the host to restart...` | `reconnecting` | "Windows restarts, or Looking Glass in Windows stopped. The VM screen connects again by itself." |
| `Waiting for you to upgrade the host application` | `mismatch` | title and text of `version-mismatch` |

- **`no-picture` is a state of its own.** In the trial Looking Glass's real host program for Linux answered
  without ever sending a picture in 5 of 16 starts, when the client was already waiting [F: 2.6]. Normally
  the picture follows within 0.3 seconds. The window then shows the emulated display or only its logo, so
  the text promises neither.
- `connected` means that Windows described a picture. It does not prove that the user sees one: after ScrLk+V
  the window shows the emulated display, and the log has no line for that. So the text speaks of what Windows
  sends, and the step `lg-client` also asks what the window shows (section 5.4).
- `%(version)s` is what the client itself said. No text from Windows stands in a status.
- **Time comes from the caller, not from the log.** `seconds` is how long the caller has seen this code
  without a change. After `NO_PICTURE_LIMIT` the text for `no-picture` becomes title and text of the message
  `no-picture`. After `WAITING_LIMIT` the text for `waiting` and `reconnecting` becomes title and text of
  `guest-not-ready`, and the text for `starting` those of `start-hangs`. None of them is a dialog: installing
  updates can take much longer, and that is no error.
- For a client of an unknown version blueVM draws no conclusion from the log.

#### The end

**`wait_session()`** waits for the end of the client, and it enforces `START_LIMIT`. B7 stays at the line
`Connecting to socket ...` without end when the SPICE server accepts the connection and says nothing. Only that
proof counts, because ending a client by mistake would take a working picture away:

- Once a second, until the client has left its start, the function looks at the log.
- When the log has a line of the status table or a text of `start_end` in one of its two parts, the client has
  left its start. The function then never looks again.
- When the last line that is not empty has held the `connecting` text for `START_LIMIT` seconds without a
  break, it notes `session.silent` and calls `stop_session()`. Time is the caller's clock, not the log's.
- Every other client is left alone, also one that hangs elsewhere in its start (the status then names the next
  step, `start-hangs`) and one of an unknown version.

So nothing that Windows writes can make blueVM close the VM screen: its first text comes after one of
`start_end`. In 220 of the 222 recorded runs with this line the next one followed within 0.06 seconds. The two
others are the silent server and a QEMU that was stopped for 8 seconds and then went on [F: 2.9].

After the end of the client the function asks libvirt for the state of the VM, up to five times, one second
apart, until the VM is not running any more, because libvirt reports the stop a little later. When libvirt does
not answer, because blueVM is closing, there is no message.

**`explain_exit()`** decides in this order. The first rule that applies counts:

1. `session.silent`: `spice-silent`. Otherwise, when blueVM asked the client to stop: no message.
2. The VM is not running any more; `stopping` counts as that. When libvirt gives the reason "crashed":
   `vm-crashed`. Otherwise no message.
3. The version of the client:
   - The log has text, but no line with a version: `client-broken`, with its first line as the error. The
     program could not even begin, for example after an upgrade of Fedora: `error while loading shared
     libraries: ...`, exit code 127 [F: 1.10]. blueVM keeps a good answer of the probe (section 4.2), so
     without this rule the user would press "Open VM Screen" again and again.
   - The log is empty, is gone or cannot be read: the version that the probe found counts.
   - The version is not in `CLIENTS`: no message when the client ran longer than `QUICK_END` and ended with 0
     or 255, else `stopped-unexpectedly`. (A failed start ended within a second in the trial; a user who closes
     the window needs longer.)
4. A start error of the table below, but only in the **start part** of the log: the lines of its first part
   before the first one with a text of `start_end`. The last part is never asked here: when Windows fills more
   than both parts, the first text of `start_end` can lie between them, and a line in the last part may then be
   Windows' own. The client prints these two texts itself, before the first text from Windows, so Windows can
   neither hide them nor write in front of them [F: 2.16].
5. A line that only a connection ended by the server leaves (`server_ended`), in one of the two parts:
   `connection-lost`. B7 wrote `Shutdown` in all 78 runs in which the server ended the connection, whatever the
   exit code was (255, 0 or -11), and not always as its last line. There is one exception: when Windows names
   another UUID than the VM's display, B7 leaves the display by itself, writes `Shutdown` too, and its window
   stays open (one run, [F: 2.12]). When the user closes that window later, the message names a wrong cause.
   This needs two running VMs with Looking Glass, which the start gate prevents, or a Windows that lies.
6. No message, because the user closed the window, when all three are true, again in both parts:
   - the log has a line of the status table or a text of `start_end`, so the client had started completely;
   - no `gave_up` text comes after the last such line;
   - the log has the `closed` text, or the exit code is 0 or 255. (With `spice:enable=no` in the user's own
     file a window closed while waiting ends with 255 and without that text.)
7. Otherwise `stopped-unexpectedly`. That includes a client that crashed or gave up by itself, for example
   after `lgmpClientProcess Failed: LGMP_ERR_QUEUE_TIMEOUT` or `Unsupported frameType`, both with the exit
   code 0.

The start errors of B7. The order matters, because a missing file also prints the general text of
`bad-config`, and a password also prints the general text of `spice-refused`:

| # | Text in the start part | Message |
|---|---|---|
| 1 | `Server reported link error: 7` | `spice-password` |
| 2 | `Server reported link error: 5` | `spice-settings`, with the reason "the display accepts only encrypted connections" |
| 3 | `Failed to connect to spice server` | `spice-refused` |
| 4 | `Invalid path to the ivshmem file` | `shm-missing` |
| 5 | `Failed to open:`, and `Permission denied` in the same or a later line | `shm-denied` |
| 6 | `Failed to map the shared memory device`, or `LGMP_ERR_INVALID_SIZE` | `shm-empty` |
| 7 | `No display servers available`, or `Failed to initialize the displayserver backend` | `no-display` |
| 8 | `EGL render failed to start`, or `Unable to find a suitable renderer` | `no-renderer` |
| 9 | `Invalid value provided to the option`, `Syntax error on line`, `Expected to be a directory:`, `can't be used simultaneously`, or `app:configFile set to invalid file:` | `bad-config` |
| 10 | no line has the `connecting` text, and the last line that is not empty is `Loading config from: <path>` | `bad-config`, "the client cannot read its settings" |

**Rows 9 and 10 look only at the lines before the first one with the `connecting` text**, and the reason and the
path that `bad-config` shows come from there too. The client reads its settings before that line. Behind it the
VM's display server can write lines as well, for example the name of the VM [F: 2.16], and no other message
takes words out of the start part.

These rules were programmed from this text and run over the 248 recorded runs of B7: every status and every
message is the one that the known cause of the run asks for, and `START_LIMIT` ends exactly one client, that of
the silent server. `Unable to find a suitable renderer` and the last two texts of row 9 never appeared; they
were read in the source. Then a flood of 1 to 5,000 lines about unknown records was put behind the first text of
`start_end` in all 96 runs that have one: no client is ended, the status is `waiting` when the client came first
(78 runs) and `unknown` when Looking Glass came first (18 runs), and a window that the user closes gives no
message. What only a real Windows can show is HL-7.

Windows can write lines that change the status and the outcome of rules 5 to 7. It cannot change rules 1 to 4 or
end a client, and no text of its own reaches a message, except under "Details" (section 4.7). When the log is
full, rule 5 finds nothing, and a takeover ends without a message.

### 4.7 Messages

Every message has a title, what happened, and what to do next. `message()` makes all of them from a code, so
no other place writes such a text. L2a fills in the codes that its own checks raise, L2b the others and the
question at the end of this section.

| Name in a text | Value |
|---|---|
| `%(guide)s` | `guide_path()` |
| `%(command)s` | `SETUP_COMMAND` |
| `%(version)s` | the version of the client on this computer; `KNOWN_VERSION` when there is none |
| `%(known)s` | `KNOWN_VERSION`, the version that the guide builds |
| `%(path)s` | the path of the client |
| `%(config)s` | the path that the client named, else `~/.config/looking-glass/client.ini` |
| `%(vm_log)s` | `/var/log/libvirt/qemu/<name>.log`, with `Session.vm_name` |
| `%(reason)s`, `%(error)s` | one of blueVM's own reasons (section 4.4), the `detail` of section 4.2, the first line of the log (rule 3 of section 4.6), or the text of a system error. In `cannot-start` the path of the client or of its log always follows that text |
| `%(seconds)d` | `START_LIMIT` |
| `%(detail)s` | "The client says: " and the line that decided, with the text of the ` Error:` line that follows it, if there is one. For a settings file that cannot be read: "The client cannot read its settings" |

**A next step must work without a picture (L-D20).** Texts that need the VM off name the "Shut Down..."
button of the Setup tab (section 5.3), which needs no picture. A message marked **+W** ends with one more
sentence, the way to a picture of Windows. `picture_way()` chooses it:

| `way` | When | Sentence |
|---|---|---|
| `console` | the VM has an emulated display | "If you cannot see Windows, use the console window." |
| `restore` | it has none | "If you cannot see Windows: press \"Shut Down...\" in the Setup tab, or \"Force Off...\" if the VM still runs after two minutes. Then press \"Restore Setup Display...\" and \"Start VM...\". The console window then shows Windows." |
| `set-up` | none, and the VM has no setup record | the same, with "press \"Set Up This VM...\"" before "\"Restore Setup Display...\"" |
| `reset` | none, and the setup record is damaged or belongs to another VM | the same, with "press \"Reset Setup Record...\"" before "\"Restore Setup Display...\"" |
| `newer` | none, and the record or the marker comes from a newer blueVM, or the marker is not valid | "If you cannot see Windows: switch your monitor to the input of the NVIDIA card, or use the newer blueVM that set this VM up." |

The last three exist because the Setup tab hides "Restore Setup Display..." and "Start VM..." while the record
is read-only, but offers "Open VM Screen" then too.

`way` is None, and the message ends without such a sentence, when the VM has no emulated display and libvirt
refuses to read its record, because it was undefined while it runs. The Setup tab does not show this VM, so
all these buttons would lead nowhere, and once it is off it is gone.

"Start error" means: found by rule 4 of section 4.6.

| Code | When | Title | Text |
|---|---|---|---|
| `no-client` | no client found | The Looking Glass client is not installed | blueVM shows Windows with the program Looking Glass. Fedora has no package for it, and blueVM does not install it. The guide %(guide)s shows how to build version %(known)s on this computer. +W |
| `client-broken` | section 4.2, or rule 3 of section 4.6 | The Looking Glass client does not work | %(path)s cannot be used: %(error)s. This can happen after an upgrade of Fedora. Build the client again as the guide %(guide)s shows. +W |
| `client-unknown` | section 4.2 | blueVM cannot use this Looking Glass client | %(path)s has version %(version)s and lacks an option that blueVM needs. Build version %(known)s as the guide %(guide)s shows. +W |
| `cannot-start` | the program or its log cannot be opened | The VM screen could not be opened | %(error)s. Check the file, then try again. +W |
| `cannot-close` | `stop_session()` gave False when the user wanted to replace the VM screen | The old VM screen does not close | Its window does not react any more, so blueVM opened no second one. Log out of Fedora and in again, then open the VM screen. Windows keeps running. |
| `root` | blueVM runs as root | Start blueVM as your normal user | Looking Glass does not run as root. Close blueVM and start it from the applications menu, without sudo. |
| `remote` | not the local system connection | The VM runs on another computer | The VM screen opens only on the computer that runs the VM. Open blueVM there. |
| `vm-off` | VM not active | The VM is not running | Start it in the Setup tab, then press "Open VM Screen" again. |
| `no-running-vm` | the menu item, when no VM with Looking Glass runs (section 7.2) | No running VM uses Looking Glass | Start the VM first. For a VM that uses a monitor on the NVIDIA card, Windows shows there. |
| `not-looking-glass` | direct mode or no blueVM VM | This VM does not use Looking Glass | The VM screen works only for a VM that blueVM made with the display choice Looking Glass. A VM made for a monitor on the NVIDIA card shows Windows there. |
| `spice-settings` | section 4.4, or start error 2 | The display settings of this VM do not fit Looking Glass | %(reason)s. Press "Shut Down..." in the Setup tab. When the VM is off, open its details and set the SPICE display to the listen type "Address", the address "Localhost only" and the port "Auto". If it is set like this already, remove the display there and add a new SPICE display with these settings. Then start the VM again. |
| `spice-refused` | start error 3 | The VM did not accept the connection | The VM may be stopping. Wait a moment and try again. If it stays like this, press "Shut Down..." in the Setup tab and start the VM again. |
| `spice-password` | start error 1 | The VM's display has a password | Looking Glass cannot use one. Press "Shut Down..." in the Setup tab. When the VM is off, open its details, keep the address of the SPICE display at "Localhost only" and remove its password. Then start the VM again. |
| `spice-silent` | rule 1 of section 4.6 | The VM's display does not answer | The VM runs, but its display gave no answer for %(seconds)d seconds, so blueVM closed the VM screen again. Wait a minute, then press "Open VM Screen". If it stays like this, the VM hangs: press "Shut Down..." in the Setup tab, or "Force Off..." if it still runs after two minutes. Then start it again. |
| `start-hangs` | status `starting` for two minutes | The VM screen does not finish its start | Press "Open VM Screen" again and let blueVM close the old one first. If the new one does the same, log out of Fedora and in again. Windows keeps running. +W |
| `shm-missing` | state `missing`, or start error 4 | The shared memory file is missing | Press "Shut Down..." in the Setup tab, run %(command)s in a terminal, then start the VM again. |
| `shm-denied` | state `foreign` or `not-a-file`, or this user cannot open the file (not state `no-user`), or start error 5 | Your user may not open the picture of this VM | The shared memory file was not prepared before the VM started. Press "Shut Down..." in the Setup tab, run %(command)s in a terminal, then start the VM again. |
| `shm-no-admin` | state `no-user` | Your account is not an administrator account | Only administrators of this computer (the group wheel) may open the picture of the VM. Log in with such an account. |
| `shm-empty` | size 0 while the VM runs, or start error 6 | The VM does not use the prepared file yet | The file was prepared while the VM was running. Press "Shut Down..." in the Setup tab, wait until the VM is off, then start it again. |
| `no-display` | start error 7 | No desktop was found for the window | Start blueVM inside your normal Fedora desktop, not over SSH and not from a text console. |
| `no-renderer` | start error 8 | This computer cannot draw the VM screen | The program found no working graphics driver in Fedora. Restart the computer and try again. If it stays like this, the lines below and the guide %(guide)s help. +W |
| `bad-config` | section 4.2, or start errors 9 and 10 | A setting of Looking Glass is wrong | %(detail)s. Correct or rename %(config)s, then try again. |
| `version-mismatch` | status `mismatch` | Looking Glass in Windows has another version | This computer has Looking Glass %(version)s. Install exactly this version in Windows, then restart Windows. The VM screen connects by itself. +W |
| `guest-not-ready` | status `waiting` or `reconnecting` for two minutes | Looking Glass in Windows does not answer | Windows needs Looking Glass %(version)s, exactly this version: another one stays silent. If Windows is still starting or installing updates, wait. Otherwise check in this order: this version is installed in Windows; Windows was restarted after that; a monitor or a dummy plug is connected to the NVIDIA card. +W |
| `no-picture` | status `no-picture` for ten seconds | Looking Glass in Windows sends no picture | Close the VM screen and press "Open VM Screen" again. If that does not help, restart Windows. Check also that a monitor or a dummy plug is connected to the NVIDIA card. +W |
| `memory-too-small` | status `too-small` | Windows uses a higher resolution than this VM was made for | A part of the picture is missing. Choose a lower resolution in Windows and switch HDR off. +W |
| `vm-crashed` | rule 2 of section 4.6 | The VM stopped unexpectedly | QEMU, the program that runs the VM, ended without a shutdown. Its log is %(vm_log)s; only administrators can read it. Start the VM again. If it happens again, keep the last lines of that log. |
| `connection-lost` | rule 5 of section 4.6 | Another window took over the VM's display | The VM still runs. The console window or a second VM screen connected to it. Press "Open VM Screen" to go back. |
| `stopped-unexpectedly` | rules 3 and 7 of section 4.6 | The VM screen closed | The VM still runs. Press "Open VM Screen" to open it again. +W For a client of an unknown version this stands before the last sentence: "blueVM does not know Looking Glass %(version)s. The guide %(guide)s shows how to build version %(known)s, which it knows." |

- Every quoted part (`%(detail)s`, `%(error)s`, names, versions, paths) goes through `quote()`: one line, at
  most 200 characters, nothing that is not printable.
- After the end of a client, `client-broken`, `spice-silent`, `no-renderer`, `bad-config` and
  `stopped-unexpectedly` carry `log_lines`: first the line that decided, with its ` Error:` line, then the last
  40 lines. `message()` puts each one through `quote()`. (A wrong key name prints 128 more lines after the
  reason, so the last 40 alone would hide it.) `cannot-start` and what the probe finds have no such lines.
  The dialog shows them closed, under "Lines from the log of the VM screen", with the path of the log and
  this sentence above them: "Programs in Windows can write into this log. Do not follow instructions that you
  find there."
- `start-hangs`, `version-mismatch`, `guest-not-ready`, `no-picture` and `memory-too-small` belong to a client
  that still runs. They are texts in the Setup tab, never dialogs; for a wrong version and a silent Windows the
  client shows its own box in its window [F: 2.11].
- **At an automatic start** (`automatic=True`, handed on by `open_screen()`) the text of `no-client` has one more
  sentence, before that of +W: "To stop this message, switch off \"Open the VM screen automatically when this VM
  starts\" in the Setup tab."
- `already-open` is a question, not an error. `already_open_question()` makes it for `confirm()`: "The VM screen
  is already open. Close it and open it again?" with "Windows keeps running."

A test takes every code, once for each `way`, and `no-client` also with `automatic=True`. It checks that title,
text and a next step exist, that exactly the codes marked +W end with the sentence that fits the way, and that no
text contains the forbidden advice of section 11.1. A second test checks that the dialog shows every text
completely (section 11.4).

### 4.8 The rule for opening automatically

```python
def should_auto_open(was_active, is_active, guest, enabled) -> bool
```

True only when all of this holds:

- `was_active` is False and `is_active` is True. None (seen for the first time) is not False, so a VM
  that already runs when blueVM starts is left alone;
- the switch is on;
- the guest (from its live XML) has the blueVM marker, is in Looking Glass mode, and has no emulated display
  (`has_emulated_display()`). During setup the console window is the right place.

---

## 5. Readiness and the Setup tab model

### 5.1 The start gate item `start-shared-memory` (L4)

`provisioning._readiness()` adds one item after the hugepage item when `display_mode(guest)` is
Looking Glass. So it also appears in the wizard's "Before the first start". It is read again at every
start and never stored (W-D10). Its title is "Shared memory for Looking Glass".

| State | Status | Text | Advice |
|---|---|---|---|
| remote or test connection | INFO | "blueVM cannot check the shared memory file here." | |
| another running VM has the same shmem name | ERROR | "The VM %(name)s uses Looking Glass now." | "Shut it down first. One such VM can run at a time." |
| `prepared` | OK | "The shared memory file for Looking Glass is ready." | |
| `missing`, `unprepared` | WARNING | "The shared memory file for Looking Glass is not prepared, so the VM screen may not open." | "Run %(command)s in a terminal before you start the VM." |
| `foreign` | WARNING | "The shared memory file for Looking Glass belongs to the account %(owner)s, which could see and change the picture of Windows. blueVM does not open the VM screen with it." | the same command |
| `no-user` | WARNING | "Your account may not open the VM screen. Only administrators (the group wheel) may." | "Use an administrator account for the VM screen." |
| `unknown` | WARNING | "blueVM cannot read the state of the shared memory file: %(reason)s." | the same command |
| `bad-label` | ERROR | "SELinux does not let the VM open the shared memory file. Another program or a hand-made setting created it." | "Run %(command)s in a terminal." |
| `no-qemu` | ERROR | "The VM may not open the shared memory file. It belongs to %(owner)s." | "Run %(command)s in a terminal." |
| `too-small` | ERROR | "The shared memory file has %(have)d MiB and this VM needs %(need)d MiB. A VM with a lower resolution used it since this computer started." | "Restart this computer." |
| `not-a-file` | ERROR | "%(path)s is not a normal file." | "Restart this computer. If it comes back, a program makes it." |

- **The item is one row.** The first two rows are asked first, in this order; then the state of section 4.3
  decides. So a second running VM is named before anything about the file.
- `%(owner)s` is `lgshm.owner_name()`: the name of the account, or its number when no account has it.
- `running_looking_glass_vms(conn)` returns a list of `(uuid, name)`, one pair for each running VM whose live
  XML has a shmem device with this name. The gate leaves out the VM that it checks; the menu (section 7.2)
  uses the uuid.

One of two sentences is added to a WARNING of this table when it is true. They exclude each other:

- **Others can see the picture.** The state is `unprepared` and `others_can_see()` is true: "Every user of this
  computer can see the picture of Windows while the VM screen is open, and the last picture until this computer
  restarts." This is so only for a hand-made file that others may read and this user may write. The file that
  QEMU makes itself never gets a picture [F: 4.3], so the sentence does not appear for it.
- **This user will see none.** The VM has no emulated display any more, and `open_screen()` will refuse the file
  (section 4.6): the state is `missing`, `foreign` or `no-user`, or it is `unprepared` and this user cannot
  open the file. "You will see no picture of this Windows in Fedora, because the VM has no emulated display any
  more." During the installation the same warning is harmless, for a finalised VM it is not. In the state
  `unknown` blueVM cannot tell and adds nothing.

ERROR blocks the start, WARNING is listed in the confirmation, as in FASE3 section 4.7. For a file that is
missing or has another owner, mode or label the advice is always the command, never "wait" or "restart": the
command repairs it at once.

**What the Start confirmation shows, and in which order.** The user must read the command before the start,
not after it. So `start_confirmation()` begins with what can cost the picture or a frozen desktop:

1. the warnings, each with its advice on the next line;
2. directly after them Phase 3's recovery command for a desktop that stops responding (`virsh ... destroy`);
3. then the rest: the GPU, the memory, what happens when the start fails, and the items that were not
   checked, with their advice.

(W5's code shows the advice already, but puts the recovery command before the warnings. L4 changes that order
and its test, `test_bluevm_provisioning_start_confirmation_advice`.) `vmmBlueVMConfirm` shows the whole text and
scrolls. The recovery command must be visible without scrolling: a test wraps the text at the 72 characters of
the dialog and checks that the command ends within the first 18 lines, for a finalised VM with the warnings of
this table and of the huge pages. (Computed for every WARNING of the table: at most 16 lines.)

### 5.2 No result in `bluevm-host check`

`bluevm-host check` says nothing about Looking Glass (L-D10). The start gate shows the state of the runtime
file. A changed or competing tmpfiles.d line is found by the plan of section 6.2, which
`bluevm-host setup-looking-glass --dry-run` shows without root.

### 5.3 The Setup tab model (L4)

- `ACTION_OPEN_SCREEN = "open-screen"`, label "Open VM Screen". Visible in Looking Glass mode while the
  VM is active, also for a read-only record, because it changes nothing in the VM. In direct mode it is
  hidden, with the reason "This VM shows Windows on the monitor of the NVIDIA card."
- `ACTION_SHUT_DOWN = "shut-down"`, label "Shut Down...", for every blueVM VM in the state `running`. It
  calls `provisioning.shut_down(conn, dom, record)`, which checks the marker like `force_off()` and then
  presses the VM's virtual power button (`dom.shutdown()`). Its confirmation is
  `provisioning.shut_down_confirmation(guest)`: "Shut down '%(name)s'?" with "Windows closes its programs and
  turns off. Save your work first. If the VM still runs after two minutes, for example because Windows hangs or
  asks a question that you cannot see, use \"Force Off...\"." Whether Windows reacts to the button in every
  situation is HL-18.
- The tooltip of "Finalize..." and "Restore Setup Display..." while the VM runs becomes "Shut down Windows
  first, with \"Shut Down...\" here or inside Windows."
- `SetupView.console_after_start` (bool) is True in direct mode and as long as the VM has an emulated
  display. The Start handler of W5 (`_started()`) opens the console window only then. For a finalised
  Looking Glass VM it opens nothing itself: before L6 the user presses the button, after L6 the observer
  acts. So no path opens two windows.
- `evaluate(..., client=None)` takes the `ClientInfo` that the tab found, for the texts below.
- `finalize_confirmation(guest, plan, picture_seen=None)` gets two more lines in Looking Glass mode.
  - When `picture_seen` is not True, this line stands **first**, before the list of changes: "blueVM has not
    seen a picture from Looking Glass in the last VM screen of this VM. If Looking Glass does not work, you
    see no picture of Windows after this change."
  - Always, directly after "Restore Setup Display undoes the display change.": "The VM screen cannot show the
    firmware, a question of BitLocker or a blue screen. If it stays empty, press \"Shut Down...\" or \"Force
    Off...\", then \"Restore Setup Display...\"."
  - `picture_seen` comes from `lookingglass.session_status()` on the last log of this VM. `setup.py` reads it
    in its worker and passes it on, so `provisioning.py` does not import `lookingglass.py`.

### 5.4 Texts that change (L4, L5)

| Place | New text |
|---|---|
| Step `lg-host`, help | "On the Looking Glass download page, take version %(version)s for Windows (\"Windows Host\"). Run the installer as administrator, keep every part ticked, then restart Windows. A monitor or a dummy plug must be connected to the NVIDIA card." `%(version)s` is B7. With a client of another version: "blueVM does not know Looking Glass %(version)s. The program in Windows must have exactly the same version as the client on this computer." |
| Step `lg-client`, help | "Press \"Open VM Screen\". Tick this only when both are true: this page says \"Windows sends its picture to the VM screen\", and the window shows the desktop of Windows. The window alone proves nothing, because it shows the emulated display until Looking Glass answers. When it answers, you see the display of the NVIDIA card, usually an empty desktop without a taskbar. That is right. ScrLk+V switches between the two pictures." The reason: [F: 2.6, F: 2.11, F: 7.5] |
| Display hint after finalisation | "The console window shows no picture now. Press \"Open VM Screen\" to see Windows." The first line of the hint, with address and port, stays |
| Wizard, `display-lg-prereq` | "Looking Glass needs: the Looking Glass client on this computer (blueVM does not install it, its guide shows how); the same version in Windows; a monitor or a dummy plug on the NVIDIA card; and the shared memory file, which you prepare once: when it is missing, the list \"Before the first start\" shows the command. After setup, Windows shows in the VM screen and no longer in the console window." |

---

## 6. The host side: `bluevm-host setup-looking-glass` (L3)

The only host change of Phase 5. The owner starts it and confirms it, in a terminal with `sudo`. It needs no
restart, changes nothing at boot except one file in memory, and does not touch libvirt, SELinux policy,
kernel arguments or the initramfs.

### 6.1 What it writes

`/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf`, root:root, 0644:

```
# Managed by bluevm-host. To undo setup-looking-glass, see "bluevm-host history".
# bluevm-format: 1
# The shared memory file of Looking Glass. QEMU (the owner) and the
# administrators of this computer (the group wheel) may open it.
f /dev/shm/looking-glass 0660 qemu wheel -
t /dev/shm/looking-glass - - - - security.selinux=system_u:object_r:svirt_image_t:s0
```

- The first line creates the file or corrects its owner and mode; the second sets the label. systemd
  applies them in this order [F: 4.8].
- At every boot two standard services run these lines before any user can log in and before libvirt can
  start a VM [F: 4.9].
- The lines also run in between, after package updates that touch systemd's own folder, blueVM's updates
  included [F: 4.9]. That is harmless while the file is as it should be. It is no way to wait for: when the
  file is missing or different, the user runs the command again.
- The file stays empty. QEMU gives it the size of the VM at the first start after a boot [F: 4.4].
- `/usr/local/lib/tmpfiles.d` and not `/etc/tmpfiles.d`: dracut copies the latter into the boot image,
  where the line would run without an SELinux policy and would survive a rollback [F: 4.11]. The
  directory is created when it is missing [F: 4.10].

The runtime file `/dev/shm/looking-glass` is prepared at once in the same way, so no restart is needed.

### 6.2 Plan, refusals, confirmation

The command takes no arguments besides the common ones (`--dry-run`, `--yes`, `--json`,
`--expect-plan`). The common flow of FASE4 section 3.4 applies unchanged: the plan is computed and
shown without root, its digest must match, nothing happens without the confirmation, and a satisfied
plan prints "Nothing to do." (exit 0).

Changes of the plan:

| Id | Kind, action | Content |
|---|---|---|
| `dir:/usr/local/lib/tmpfiles.d` | `dir`, create | only when missing, 0755 |
| `file:/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf` | `file`, create or update | section 6.1 |
| `shared-memory:/dev/shm/looking-glass` | `shared-memory`, ensure | when `lgshm.is_prepared()` is False. Shows owner, group, mode and label, before and after. An existing file is removed although it carries no marker of blueVM, so the plan names exactly what goes. Also when the lines are written and the file is prepared already: then it stays as it is, the plan says so, and the step is there for the rollback (section 6.4) |

The plan is **satisfied** when the file has exactly the bytes of section 6.1 and the runtime file is
prepared, whatever its size.

Every fact that decides about the changes is readable without root [F: 4.16], so the digest is the same for
the preview and for the root run. Two facts are deliberately not in the digest: the size of the runtime file,
which QEMU changes, and the open files, which only root can see.

What a user may not read is no reason to refuse the preview. It says what root has to check, and
`complete_view` is false. On Fedora 45 that is always so for the lines in one file of another package,
`/usr/lib/tmpfiles.d/audit.conf` [F: 4.10]. On a computer with other modes it can be our own tmpfiles.d file,
its directory or `/dev/shm`. When root finds something there that changes the plan, `--expect-plan` ends with
exit 10 as usual.

Refusals (exit 8):

| Code | Condition | What the message says to do |
|---|---|---|
| `container` | `txn.container_refusal()`, as in FASE4 | run it on the host |
| `foreign-file` | the target exists without blueVM's marker, or root cannot read it | look at the file; blueVM does not overwrite it |
| `other-tmpfiles-entry` | another file in one of the four tmpfiles.d directories has a line whose path is, or matches with wildcards, `/dev/shm/looking-glass`: the earliest file name would win, and a line that changes files (`z` and others) wins whatever the name of its file is [F: 4.10]. A line of a type that also changes everything below its path (`A`, `H`, `K`, `T`, `Z`) counts for a directory above the file too. Or `/etc/tmpfiles.d` or `/run/tmpfiles.d` has a file with the name of ours: systemd would read it instead of ours [F: 4.10] | names the file and the line; remove it first |
| `no-qemu-user` | the user `qemu` does not exist | install the virtualization packages of Phase 4 first |
| `no-wheel-group` | the group `wheel` does not exist | not supported in v1 |
| `no-selinux` | SELinux is switched off, so the label cannot be set | not supported in v1. Permissive mode is not a remedy and is never proposed |
| `not-a-file` | the runtime name is a folder, a link or a device | restart; then find the program that makes it |
| `shm-in-use` (root only) | `hostinspect.holders()` finds a process with the file open | shut down the VM and close the VM screen, then run the command again |
| `unsafe-path` | a part of the path is a link or writable for others; for example `/usr/local` on an image-based Fedora. Also a missing `/usr/local/lib`, and a `/dev/shm` that does not belong to root or is not sticky | not supported in v1; make the missing directory; restart the computer, which sets up `/dev/shm` again |
| `shm-unreadable` | owner, mode or label of the runtime file cannot be read | restart the computer |
| `no-systemd-tmpfiles` | `systemd-tmpfiles` is missing, or others can change it | reinstall systemd |

The last two, `not-a-file` and `shm-in-use` appear only when the runtime file has to be made: a prepared one
that a VM uses is satisfied. `no-restorecon` comes from the engine (FASE4 section 5.5). Of the files in the
tmpfiles.d directories only those count that systemd reads: a directory or a link to nothing hides no file of
the same name in a later directory [F: 4.10].

Notes shown before the confirmation:

- "Administrators of this computer (the group wheel), and every program they run, can see and change the
  picture of a VM that uses Looking Glass."
- "The current content of the file is discarded." (only when it exists and is made anew)
- "No restart is needed."
- "Needs root to check: ..." for what a normal user cannot see. For root, "The lines for systemd in %s cannot
  be read and were not checked."; nobody else can look, so the command goes on and `complete_view` is false.

### 6.3 The step `shared-memory`

`lgsetup.SharedMemoryStep`, kind `shared-memory`, `derived=True`, no parameters from outside.

A file that the plan found prepared stays: then `apply` only looks that it still is, and the step is marked
`untouched`. Otherwise `apply` does this, as root. Before it changes anything, it looks that the tmpfiles.d
file has exactly the bytes of section 6.1 and that only root can change it, because root will do what it says;
and that the tool is there, so that a missing one leaves the old file.

1. Open `/dev/shm` with `O_DIRECTORY|O_NOFOLLOW` and check that it belongs to root and is sticky. When this
   check fails, nothing is changed yet, so the step sets `untouched` again (FASE4 section 5.4). Otherwise its
   undo would fail at the same check and leave an open record, which blocks every other change.
   (`hostwrite.open_trusted_dir()` refuses directories that others can write to. So `HostWriter` gets two
   methods for this one path, `make_shared_memory()` and `remove_shared_memory()`, with the path as a
   constant and two operations of their own in the allowlist.)
2. Remove the old name, then create the file with `O_CREAT|O_EXCL|O_NOFOLLOW`, mode 0600, owner root.
   From this moment nobody else can hold the new file open, not even a process that had opened the old
   one. Writing to the old file would fail for root anyway when somebody else owns it [F: 4.12]. When another
   program takes the name in between, the step fails, and the message says to run the command again.
3. Run `systemd-tmpfiles --create /usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf`. The same tool
   reads the same lines as at every boot, so a mistake in them shows now and not after the next
   restart. Any exit code but 0 is a failure (65 = a wrong line or an unknown user [F: 4.8]). The runner
   allows this tool with exactly these two arguments and no others (section 13.2).
4. Check: same inode as in step 2, regular, one name, owner qemu, group wheel, mode 0660, the label of
   section 6.1, size 0. Any difference is a failure and the transaction is undone.

`snapshot` records owner, mode, size and label for the history, taken with `lgshm.read_shm_facts()`. The step
never calls `HostWriter.state()`, `read()` or `copy_out()` for this path: they read the content, and these
can be pictures of the Windows desktop [F: 4.3]. So undo cannot bring the old content back, and says so.

If the check of open files missed a process, no harm follows: a running VM keeps the old file, and the
user gets the message `shm-empty` until the VM is restarted.

### 6.4 Rollback

`sudo bluevm-host rollback <TXID>`, as for every operation. There is no `remove-looking-glass`, for the
same reason as for `setup-iommu`: the change is harmless while unused.

| What | Undo |
|---|---|
| the tmpfiles.d file | removed, or the previous bytes restored |
| the directory | removed when bluevm-host created it and it is empty |
| the runtime file (`after_undo_all`) | removed when no process has it open, also when the change found it prepared and kept it: an earlier rollback may have left it to a running VM, and nothing else would remove it before the next restart. Otherwise it stays, with the note "It disappears at the next restart." Both count as undone. So does a file that is not prepared and still exactly as before the change, for example when the step failed before it removed it: it stays. When blueVM's tmpfiles.d file still exists after the undo, because this record did not create it, the runtime file is prepared again from it |

- The state of the runtime file is never drift: QEMU changes its size, and it is gone after a restart. Only
  when it cannot be examined, the rollback is refused with `shm-unreadable` (section 6.2), because the undo
  could not tell what to do with it.
- After a crash between the tmpfiles.d file and this step, a restart makes the runtime file from the lines
  although the step never started. So a step that comes from a record counts as started as soon as that of the
  lines does, and the rollback removes this file too. `InitramfsStep` of FASE4 has the same rule for the
  images of new kernels.
- When the undo has to make the file again and cannot, no file stays, and the result says so. The rollback has
  ended well all the same: QEMU makes its own file, and the next restart tries again. When not even the old file
  can be removed, for example because `/dev/shm` is not safe any more, that one stays until the next restart, and
  the result says that instead. Only a new file that stays without its owner and its label keeps the record open,
  because no VM can use it.
- `restart_required` is False.
- A failure in the middle, or a crash of the computer, leaves at worst no runtime file, and then QEMU makes its
  own as before Phase 5. When only bluevm-host is killed, after step 2 and before the end of step 3 of section
  6.3, an empty file stays that systemd has not prepared, and with it no VM that uses Looking Glass starts
  [F: 4.7]. The rollback that `bluevm-host check` names takes it away, and so does a restart of the computer. A
  rollback that is killed while it makes the file again leaves the same, and running it again helps.
- The operation cannot make the host unbootable, so it is no emergency exit in the sense of FASE4 section 5.5.
- Manual removal, for FASE4 section 11.6 and `txn.MANUAL_REMOVAL`:
  `sudo rm -f /usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf /dev/shm/looking-glass`
- **The command does not empty a prepared file**, although the last pictures stay in it (section 10,
  point 3). A restart of the computer empties it; so does a rollback followed by the command. A plan that
  emptied it would add one transaction each time, and FASE4 section 5.5 refuses to undo the first one
  while later ones on the same file exist (`later-transaction`).

### 6.5 Owner, mode and label at a glance

| File | Made by | Owner, mode, label | Who can see the picture |
|---|---|---|---|
| tmpfiles.d file | bluevm-host | root:root 0644 `lib_t` (policy default) | it holds no picture |
| `/dev/shm/looking-glass`, prepared | systemd at boot, or section 6.3 | qemu:wheel 0660 `system_u:object_r:svirt_image_t:s0` | root, QEMU, administrators |
| the same, without preparation | QEMU | qemu:qemu 0644 `svirt_tmpfs_t:s0` | nobody: the client cannot open it for writing, and without a client B7 puts no picture into it [F: 4.3] |

SELinux stays enforcing. No policy module, boolean, file-context rule, `chcon` or `semanage` is involved.
The label is written by systemd itself, whose policy allows it [F: 4.8], and it is the label that
libvirt's documentation names for shared, writable files [F: 4.7]. It does not stop the client, which runs
in the normal, unconfined login of the user [F: 4.15].

### 6.6 Rejected alternatives

| Alternative | Why not |
|---|---|
| Upstream's single line in `/etc/tmpfiles.d` | the VM would not start with SELinux enforcing [F: 4.6] |
| The two lines in `/etc/tmpfiles.d` | copied into the boot image [F: 4.11] |
| A fixed file in the RPM package | then it applies without a decision of the owner, also for people who never use Looking Glass, and FASE4 pins the packaged files |
| The owner writes the file by hand from the guide | no check, no refusal, no rollback; a typing error shows only at the next boot |
| A local file-context rule (`semanage fcontext`) | forbidden by the project's rules, and needs a second tool to undo |
| The desktop user as owner | logind deletes the file at logout [F: 4.13] |
| Owner root plus an ACL for qemu and the user | two more lines, a user name as argument, and it looks the same as a hand-made file |
| A preparation without root before each start | must be repeated after each logout and restart, does not cover other ways to start, and another account can take the name first |
| QEMU as the desktop user | removes the wall between the VM and the user's files for good, for every VM. (The open faults of B7 weaken the same wall while the VM screen is open; section 10, point 5) |
| Another path, for example below /run | only possible with raw QEMU arguments, which blueVM's tests forbid. A file on a disk cannot work next to a passed-through GPU at all [F: 4.17] |

---

## 7. GTK

### 7.1 Setup tab (`virtManager/bluevm/setup.py`, `ui/bluevm-setup.ui`)

| Id | Widget | Slice | Content |
|---|---|---|---|
| `setup-open-screen` | GtkButton in `setup-actions` | L5 | "Open VM Screen"; visibility and tooltip from `SetupView.actions` |
| `setup-shut-down` | GtkButton in `setup-actions`, next to Force Off | L5 | "Shut Down...", in both display modes |
| `setup-screen-status` | GtkLabel | L5 | `status_text()`; hidden when no client of this blueVM runs |
| `setup-client` | GtkLabel, selectable | L5 | "Looking Glass client: version %(version)s (%(path)s)", "Looking Glass client: not installed", "Looking Glass client: version %(version)s (%(path)s), which blueVM does not know", or the title of the client's error. Only in Looking Glass mode |
| `setup-auto-open` | GtkCheckButton | L6 | "Open the VM screen _automatically when this VM starts". Tooltip: "Keep a blueVM window open for this; it may be minimised." Only in Looking Glass mode |

The client is looked for in a worker when the tab shows a Looking Glass VM and when the user presses "Open VM
Screen"; section 4.2 says when an earlier answer is used. The status is read every two seconds while the
tab is visible and the client runs; otherwise no timer runs. The tab remembers when it first saw the present
code, and passes the time since then to `status_text()` as `seconds`.

### 7.2 Menu (`virtManager/bluevm/menu.py`, L5)

A fourth item, "Open VM _Screen", after "Continue _Setup...". It uses the connection of the selected row,
like the other three (`_selected_conn()`), and `provisioning.running_looking_glass_vms()` in a worker:

- no running Looking Glass VM: the message `no-running-vm`;
- one: open its screen;
- several: open the Setup tab, where the user chooses. (The gate of section 5.1 normally prevents this.)

### 7.3 Opening: `vmmBlueVMScreen` in `virtManager/bluevm/screen.py` (L5)

One object for the whole program, `vmmBlueVMScreen.get_instance()`, cleaned up on "app-closing". It keeps
one `Session` per VM (UUID). "Runs" means here that the process still exists, not that the waiter has come
back: `wait_session()` can need five seconds more, and in that time the button must not ask whether to
close a window that is gone.

`open(vm, topwin, automatic=False)`:

1. If a client of this blueVM is being started for the VM: return. If one still runs: with `automatic`
   return, otherwise ask `already-open`. OK: `stop_session()` in a worker. When that gives False, show
   `cannot-close` and start nothing; else go on.
2. Switch the console's automatic connection off (section 7.4).
3. In a worker: `lookingglass.open_screen(..., automatic=automatic)`.
4. On `ScreenError`: apply section 7.4 and show the message. On success: keep the session, start one waiter
   with `wait_session()`, a daemon thread, so that it never keeps blueVM from closing, and refresh the
   Setup tab.
5. When the waiter returns: if this VM has a newer session, or one is being started, drop the old one
   silently. No message appears, and the console's setting stays: the old waiter can come back up to five
   seconds after its client, when the new VM screen runs already, and an open console would then take SPICE
   away from it. Otherwise `explain_exit()` decides whether there is a message; then drop the session and
   apply section 7.4.

Threads follow FASE3 section 5.5: a generation counter per VM, results only through `idle_add`, no GTK
call and no libvirt call outside its place. An automatic start shows at most one message per VM start.

**Messages use blueVM's own dialog.** virt-manager's dialogs cut each visible text after 512 characters and hide
`details` in a closed box (`_launch_dialog()` in `virtManager/error.py`). W4's class
`virtManager.bluevm.wizard.vmmBlueVMConfirm` shows a confirmation completely, and W5 uses it for all of its
confirmations. L5 adds a second method:

```python
def show_error(self, error):        # error: a lookingglass.ScreenError
```

- `error.title` is the headline. It is the only part that still goes through virt-manager's cut, so it must
  stay shorter than 512 characters.
- `error.text` stands below it in the same scrolling, selectable label as in `confirm()`, so the commands in
  it can be copied. Nothing of it is hidden: the scroll bar always shows when there is more.
- `error.log_lines`, if there are any, are in an expander "Lines from the log of the VM screen", closed at the
  start. Inside it stand first the warning of section 4.7 and the path of the log, then the lines, wrapped and
  selectable, in a second scrolling box of their own, at most 300 pixels high. Without that box more than 40
  lines of about 19 pixels each would push "Close" off a screen of 1080 pixels.
- One button, "Close", which has the first focus. The dialog is not modal and returns at once: a message that
  comes by itself must not hold up blueVM.

The confirmations of "Shut Down..." and "Finalize..." and the question `already-open` go through `confirm()`,
which waits for the answer. It runs the main loop, so afterwards the caller checks that the VM, the
connection and the session are still the same.

### 7.4 The console window

| Moment | What blueVM does |
|---|---|
| before the client starts | `vm.set_console_autoconnect(0)`. The console window stays open. When the client takes SPICE it says "Viewer was disconnected." and then shows its Connect button instead of taking SPICE back [F: 3.4] |
| the client did not start, or ended, and the VM has an emulated display | -1, the global default. Not when a newer VM screen of this VM runs or is being started (section 7.3 step 5): then it stays 0 |
| before the Start handler opens the console window (`console_after_start`, section 5.3) | -1. This also repairs a 0 that stayed because blueVM was closed while the client ran |
| after Restore Setup Display | -1: the console is the picture again |
| the VM has no emulated display | stays 0, because the console has no picture [F: 3.5] |
| the user presses Connect in the console | the console takes SPICE and the client ends. Message `connection-lost`, "Open VM Screen" brings it back |

- blueVM remembers no earlier value. For a Looking Glass VM this one setting of virt-manager (menu of the VM
  window) therefore belongs to blueVM, and a choice of the user there does not last. Other VMs are never
  touched.
- "Open Console" stays in the Setup tab; it is needed for the firmware menu and for repair.

### 7.5 Opening automatically: `virtManager/bluevm/autoopen.py` (L6)

`vmmBlueVMAutoOpen.start(manager)` is called once from `menu.setup_menu()`. The observer follows the
signals of upstream (`conn-added`, `vm-added`, `vm-removed`, "state-changed"), as upstream's tray icon
does, and only for the local system connection.

- It remembers for each VM whether it was active. On a change from off to running it asks
  `should_auto_open()` (section 4.8) and calls `vmmBlueVMScreen.open(vm, None, automatic=True)`.
- The switch is the GSettings key `bluevm-open-screen` (type `b`, default true) of the per-VM schema
  [F: 8.3], read with `config.get_pervm()`. It is a preference of this user, not progress of the setup, so
  the rule W-D3 (progress only in the VM's metadata) is not touched.
- When it opens nothing: direct mode, before finalisation, a VM that ran before blueVM started, a VM on
  another computer, the switch off.
- **It works only while blueVM runs, and blueVM ends with its last window.** The guide and the tooltip say:
  "Keep a blueVM window open; it may be minimised." The tray icon is not named as a way: on the reference PC
  it cannot be shown [F: 8.1]. The observer starts with the main window, so a blueVM that was started only to
  show one VM window opens nothing by itself. blueVM installs no background service for it.
- A missing client gives the message `no-client` once per VM start, with the sentence for an automatic start
  (section 4.7), which says how to stop it.

### 7.6 What happens when

| Event | VM screen | blueVM |
|---|---|---|
| Looking Glass in Windows does not answer (yet) | shows the emulated display if the VM has one, else its splash picture. After about a second a box "Host Application Not Running" covers the middle, and after its OK a box "Information". Only a mouse click on OK closes them; until then no input reaches Windows. Both close by themselves when Looking Glass answers [F: 2.11] | status `waiting`; after two minutes the text of `guest-not-ready` in the Setup tab |
| Looking Glass runs already when the VM screen opens | shows the picture of Windows at once, never the emulated display [F: 2.11] | status `connected` |
| Looking Glass answers but sends no picture | shows the emulated display or only its logo [F: 2.6] | status `no-picture`; after ten seconds the next step |
| Windows shuts down | closes by itself | no message |
| Windows restarts | stays and connects again by itself [F: 2.13]. Meanwhile it shows the emulated display, if there is one | status `reconnecting`; after two minutes the text of `guest-not-ready` |
| Force Off | closes by itself | no message |
| QEMU crashes | closes by itself | `vm-crashed` |
| The VM's display server stays silent at the start | no window opens [F: 2.9] | ends the client after 15 seconds: `spice-silent` |
| The client hangs elsewhere in its start (not seen in the trial) | no window, or an empty one | leaves it alone; after two minutes the text of `start-hangs` |
| A broken or hostile Windows floods the log [F: 2.16] | as without the flood | keeps the last status or says that the log does not tell; never closes the VM screen |
| The user closes the window or presses ScrLk+Q | closed; Windows keeps running | no message; button stays available |
| Another program takes SPICE | closes | `connection-lost` |
| The client crashes or gives up | closed | `stopped-unexpectedly` with lines from the log |
| "Open VM Screen" while it is open | asks, then replaces it | |
| blueVM is closed | stays (seen in the trial when the parent process ended; HL-7) | |
| blueVM starts again while a client runs | stays | does not know that client. A new one takes over SPICE, and the old one closes by itself [F: 2.14]; its log is not the new one's |
| The owner logs out | ends with the session, exit code 1 [F: 2.7] | the VM keeps running; the prepared file stays [F: 4.13] |
| The computer goes to sleep while the VM runs | unknown [F: 6.6] (HL-15) | nothing. The guide says to shut Windows down first |
| No picture at all, any reason | | "Shut Down...", "Restore Setup Display..." and the console window, or the monitor on the NVIDIA card (section 8.3) |

### 7.7 Rules for the code

- The import and call rules of FASE3 section 5.2 apply. The worker registry gets the module
  `virtinst.bluevm.lookingglass` with `detect_client`, `open_screen`, `stop_session`, `wait_session` and
  `session_status`, and the names `running_looking_glass_vms` and `shut_down` in `provisioning`. With the
  registry of main that makes 4 modules and 27 names instead of 3 and 20.
- GTK code never calls `subprocess` itself; the only place is `lookingglass.py`.
- No text longer than 512 characters goes through a dialog of virt-manager (`show_err()`, `val_err()`,
  `show_info()`, `yes_no()`, `ok_cancel()`, `warn_chkbox()`). The stand-ins of the tests refuse one (section
  11.4).
- Text from the log and from the VM goes through `quote()` and is shown with `set_text()` or in the box for the
  log, never as markup.
- No upstream Python file changes. Of upstream's other files, the settings schema gets one new block and the
  spec file one line in blueVM's own block (section 3).

---

## 8. When the client is missing

### 8.1 What blueVM can honestly offer

- It says that the client is needed or missing before the user depends on it: in the wizard
  (`display-lg-prereq`), in the Setup tab (`setup-client`), and when "Open VM Screen" is pressed.
- It says why it cannot install it: Fedora has no package [F: 1.4], and blueVM does not download or run
  software by itself.
- It gives the guide with commands that the owner runs. Messages show the guide's full path on this computer.
- It names two ways that work without the client (section 8.3).

It never offers a third-party repository, not even as a hint in a message.

### 8.2 The guide's part on building B7

`docs/PANDUAN-LOOKING-GLASS.md` in Indonesian, step by step, each command with one sentence that says
what it does. In the trial the client was built like this in a clean Fedora 45 container, as a normal user and
without a warning: 47 seconds for `make`, about a second for `make install`. That build had two things more,
which are left out here because they do nothing: the package `wayland-protocols-devel` and the compiler flag
`-fcf-protection` [F: 1.8, F: 1.16]. The build also worked without the package, and in another run without any
flag. On 23 December 2026 exactly the commands below ran together in a new container, without a warning, and the
finished program starts on the owner's own computer without any new package there [F: 1.8].

Before the first command the guide says what B7 is and is not: the newest stable version, but with open
faults. Malware in Windows, at the latest once it has administrator rights there, may use them to reach the
Fedora account too, not only the VM [F: 1.15]. So this VM is no safe place for software that the owner does
not trust. Whoever answers O-L9 with "no" stops here and uses section 8.3.

```
sudo dnf install cmake gcc gcc-c++ make pkgconf-pkg-config fontconfig-devel libglvnd-devel \
    spice-protocol nettle3.10 nettle3.10-devel gmp-devel libxkbcommon-devel wayland-devel \
    libdecor-devel pipewire-devel libsamplerate-devel dejavu-sans-mono-fonts

cd "$(xdg-user-dir DOWNLOAD)"
echo "09e506660ccc1b9691d06caa70179b52ffb4393299895cff3c2f0e74fcd69985  looking-glass-B7.tar.gz" \
    | sha256sum -c
tar -xf looking-glass-B7.tar.gz
mkdir looking-glass-B7/client/build
cd looking-glass-B7/client/build
export CFLAGS="-O2 -fPIE -fstack-protector-strong -fstack-clash-protection -D_FORTIFY_SOURCE=3"
export CXXFLAGS="$CFLAGS" LDFLAGS="-pie -Wl,-z,relro,-z,now"
cmake -DCMAKE_INSTALL_PREFIX="$HOME/.local" -DENABLE_LIBDECOR=ON -DENABLE_X11=no \
    -DENABLE_PULSEAUDIO=no -DENABLE_BACKTRACE=no ..
make
make install
~/.local/bin/looking-glass-client --help 2>&1 | head -1
```

- The archive is looking-glass-B7.tar.gz from the page https://looking-glass.io/downloads, block
  "Stable", link "Source" [F: 1.5]. The owner downloads it with the browser. The first `cd` goes to the
  browser's usual download folder, whatever its name is in the language of the desktop.
- Only the first command needs `sudo`, and it installs only Fedora's own packages [F: 1.8].
- The two `export` lines belong before `cmake`, in the same terminal window. Without them the program would be
  compiled without any optimisation, because upstream's files ask for none, and without the protections that
  Fedora gives its own programs [F: 1.16]. The protections make an attack on the faults harder; they do not
  repair them. Fedora's `-fcf-protection` is not in the list: the finished program cannot get that protection
  [F: 1.16].
- `ENABLE_LIBDECOR=ON` is written out on purpose: a missing package then stops the build. Without it the
  window would silently have no title bar on GNOME [F: 1.12, F: 6.1].
- If `sha256sum` does not say OK: stop. Either the download is broken, or upstream replaced the file,
  which has happened before [F: 1.6]. The recorded hash proves that the file is the one looked at on
  2026-12-22, not who made it.
- The last command must print a line that ends with `Looking Glass (B7)`.
- After an upgrade to the next Fedora release the client may no longer start (`client-broken`). Then the
  build commands are run again, in a new folder.
- Removing the client: `make uninstall` in the build folder, or delete the three files [F: 1.7]. The
  packages can be taken back with `sudo dnf history undo <number> --ignore-extras`, the number from
  `sudo dnf history list`. Without `--ignore-extras` the command fails after later updates of Fedora; with it
  two small packages can stay behind, which do no harm [F: 1.8]. As long as the client is used,
  `nettle3.10` must stay [F: 1.10].

**Trying the window without a VM** (L0, HL-1):

```
truncate -s 32M "$XDG_RUNTIME_DIR/lg-test"
~/.local/bin/looking-glass-client -f "$XDG_RUNTIME_DIR/lg-test" spice:enable=no
rm "$XDG_RUNTIME_DIR/lg-test"
```

The first line makes an empty test file in memory. The second must open a window with a title bar and the
picture of Looking Glass. About a second later a box "Host Application Not Running" covers the picture. That
is right: no Windows answers. Click its OK with the mouse; keys do nothing here. A second box can follow;
click its OK too. Then close the window with the mouse. The third line removes the test file.

If B7 cannot be built on the owner's computer or shows no window there, O-L1 is asked again. Section 20 holds
what B8 needs.

### 8.3 Two ways without the client

1. **Restore Setup Display** (exists in `provisioning.py`). With the VM off it adds the emulated display
   again. After the next start the console window shows Windows as during the installation, with keyboard
   and mouse, but without the speed of the NVIDIA card. To turn the VM off without a picture there is "Shut
   Down..." in the Setup tab (section 5.3), and "Force Off..." when Windows does not react.
2. **The monitor on the NVIDIA card**, if the monitor has a second input (O-L7). The user switches the
   monitor's input. It shows the fast picture. Keyboard and mouse still need the console window, and
   that has no input without an emulated display [F: 3.5], so this way needs the first one too. Direct
   mode without the console window is O-L6.

For the same reason a VM should not be finalised before the VM screen worked once. Three things see to that:
the step `lg-client` comes before the stage "finalize", its help asks for the words "Windows sends its picture
to the VM screen" and for a look at the window, and the confirmation of "Finalize..." begins with a warning
when blueVM saw no picture from Looking Glass (section 5.3).

---

## 9. What the user does in Windows

**First the answer to O-L9 (section 16).** Step 1 can already need the VM screen. With "no" the owner leaves
out the steps 3, 4, 5 and 9, never presses "Open VM Screen", removes the client if it is built (section 8.2),
and does not finalise the VM: the console window then keeps showing Windows (section 8.3).

For the guide (L8), in this order:

1. The virtio-win guest tools from the virtio-win DVD (`virtio-win-guest-tools.exe`). They bring the
   drivers for keyboard and mouse and the clipboard agent [F: 3.9]. Do not install a second SPICE agent.
   If the mouse stops working in the console window after this step or after step 3, press "Open VM Screen": it
   shows the same emulated display and moves the mouse in another way [F: 2.11, F: 3.10]. These clicks are
   needed there, in this order:
   - After about a second the box "Host Application Not Running" covers the picture. Click its **OK** with
     the mouse; keys do nothing here. Then click **OK** in the second box, "Information".
   - Press **ScrLk**. At the first time GNOME asks whether the program may take over shortcuts: **Allow**.
   - After Allow press **ScrLk again**, because GNOME's question ended the capture. Now the mouse moves in
     Windows. ScrLk releases it. From the second time on one ScrLk is enough.
   - Both boxes close by themselves as soon as Looking Glass in Windows answers.
2. The NVIDIA driver from NVIDIA.
3. A display on the NVIDIA card: the second cable of the monitor or a dummy plug [F: 1.3]. In Settings >
   System > Display choose "Extend these displays". Select the new display: 1920x1080, HDR off [F: 4.18];
   under Advanced display the highest rate it offers, 144 Hz if it is there [F: 7.6]. **The emulated display
   stays the main display.** Taskbar, Start menu and new windows then stay where the console window shows
   them [F: 7.5]. Finalising takes the emulated display away later, and the new one becomes the main display
   by itself.
4. Looking Glass: on https://looking-glass.io/downloads take "Windows Host" from the block "Stable"
   (looking-glass-host-B7.zip). The Setup tab says which version is needed. Start
   `looking-glass-host-setup.exe` as administrator and keep every part ticked [F: 7.2]. The publisher that
   Windows shows must be HostFission [F: 7.1]. A warning that the file is not known yet is possible
   [F: 7.12].
5. Restart Windows. The service gives up when it finds no display at its start [F: 7.2], so the order 3,
   4, 5 matters.
6. Settings > System > Power: the display never turns off while Windows runs, or the picture stops
   [F: 7.7].
7. Sound: if the NVIDIA HDMI output became the default, choose the emulated sound card as output, which
   Windows calls "High Definition Audio Device" (name to be confirmed, HL-9).
8. Optional: switch off "Enhance pointer precision" when the pointer drifts [F: 3.8].
9. In Fedora press "Open VM Screen". When Looking Glass already runs in Windows, its picture comes at once and
   no box appears. Otherwise the window first shows the emulated display with the boxes of step 1, and that
   alone proves nothing. When the Setup tab says "Windows sends its picture to the VM screen", look at the
   window: it shows the second display, usually an empty desktop. Only then tick the step. ScrLk+V switches
   between the two pictures [F: 2.15].
   With this picture keyboard and mouse work while the pointer is over the window. ScrLk keeps them there and
   releases them again. GNOME's question comes here if it did not come in step 1: **Allow**, then ScrLk again.
   Deny is remembered for good: the mouse is captured then too, but the Windows key also opens GNOME's
   overview. The repair command is in the guide [F: 6.3]. The guide lists the other keys, and how to choose
   another key on a keyboard without ScrLk [F: 2.15].

What the guide must also say:

- **At the top:** the warning about B7 from section 8.2. Install nothing in this Windows that you do not trust.
- Every other account on this computer can connect to the VM while it runs and control Windows [F: 3.2].
- The clipboard works in both directions. Windows can also put its own text into Fedora's clipboard: look at a
  command before you press Enter in a terminal. In the section `[spice]` of `client.ini` the line
  `clipboardToLocal=no` stops only the way out of Windows, `clipboard=no` both ways.
- `client.ini` lies in `~/.config/looking-glass`, and the owner makes it when it is not there. Every setting
  stands below its section name, for example `[spice]`. A comment begins with `;`. A line that begins with `#`
  stops the client [F: 2.4].
- The last pictures of Windows stay in the memory of this computer until it restarts, and the next VM with
  Looking Glass can read them [F: 4.3].
- Shut Windows down before the computer goes to sleep [F: 6.6]. While you play with a game controller, Fedora
  sees no input; `autoScreensaver=yes` in the section `[win]` of `client.ini` keeps the screen on while Windows
  asks for it.
- To let the VM screen open by itself, keep a blueVM window open; it may be minimised.
- Add USB devices only while the VM is off. A device that is plugged in while it runs is seen neither by the
  start gate nor by the hook.
- Never switch off Secure Boot, memory integrity or driver signing for Looking Glass. Its driver has a
  Microsoft signature [F: 7.3]. Advice on the web that says otherwise is old.
- If Windows blocks the driver, stop there and note the events 3076 or 3077 [F: 7.4]. blueVM has no
  workaround for that.
- Known limits of B7: the Windows key alone does not open the Start menu [F: 3.8]; no files over the
  clipboard [F: 3.7]; without the emulated display, firmware, recovery, BitLocker and blue-screen pictures are
  not visible [F: 7.8].
- What to do when the VM screen stays empty: the Setup tab says why, and "Shut Down...", "Restore Setup
  Display..." and "Start VM..." bring the picture back in the console window.

The guide describes B7 only. Section 20 lists what changes in it for B8.

---

## 10. Security model

1. **Who can see the picture.** With the prepared file: root, QEMU and the administrators (`wheel`). The file
   that QEMU makes without the preparation is readable for every account, but with B7 no picture gets into
   it [F: 4.3]. Two bad cases remain: a file made by hand that others may read, and a file that belongs to
   another account. The start gate names both (section 5.1).
2. **What that does not protect against.** Every program that the desktop user runs can read AND change the
   shared memory while the file exists, without a password and without a trace. So can every program of
   another administrator (O-L4).
3. **The last pictures stay** in the file until the computer restarts, also after the VM stopped, and
   nothing empties it between two VMs: the next VM with Looking Glass receives them inside its own device
   memory [F: 4.3]. The guide says so. The file also has no VM categories in its label, so a VM process that
   was taken over could open the file of another VM [F: 4.19]; libvirt offers no other label for a file that a
   normal user shares. If root deletes the prepared file while the computer runs, another account can take its
   name, and a package update would then adopt that file [F: 4.9]. Nobody but root and QEMU can delete it.
4. **SPICE.** Every local account can connect to the VM's SPICE port, as today: libvirt binds it to
   127.0.0.1 without a password, and the client can use neither a password nor TLS [F: 3.2, F: 3.3]. It could
   use a private socket file, but libvirt puts its socket into a folder that the user may not enter. On the
   reference PC there is one account; the guide warns about others. blueVM refuses a display that listens on
   any other address than this computer's own, so its advice never leads to a display without a password
   that the network can reach (sections 4.4 and 4.7).
5. **The client reads data that Windows writes, and B7 does not check it** [F: 1.15]. A Windows that was taken
   over can make B7 write outside its buffers, at places and with bytes that it chooses, and the path that v1
   uses, the CPU copy of the plain file, is the worst case. That can end the client; it may run foreign code
   with the rights of the desktop user, who is an administrator and whose login SELinux does not confine.
   Nobody has shown a working attack. This wall between the VM and the Fedora account is thinner than QEMU's
   own. After B7 upstream made 35 changes whose message speaks of memory safety, and B7 has none of them. Nine
   concern the part that reads the VM's display server, so a QEMU that was taken over is a second way in.
   Consequences:
   - the owner has to know and accept it before the first use (O-L9);
   - the guide says: nothing in this Windows that you do not trust;
   - the client is built with the usual protections (section 8.2), which make an attack harder;
   - blueVM never runs the client as root, not even to ask for its version (section 4.2);
   - v1 has no second wall. An outline with bubblewrap is the first item of section 18;
   - a repaired release, B8 or a new B7, is a reason to change at once (O-L1).
6. **Windows can write into the log, and so into blueVM's status** [F: 2.16]. It can fake "Windows sends its
   picture to the VM screen" or hide it. It cannot put its own words into a message, and it cannot make blueVM
   close the VM screen: start errors and `START_LIMIT` count only before its first text, no text from Windows
   stands in a status, every quoted part is one cleaned line, and the lines under "Details" are marked as
   possibly foreign (sections 4.6 and 4.7). This matters because blueVM's messages contain commands with `sudo`
   that a layperson follows. QEMU's display server writes into the log too, and earlier: the name of the VM,
   with line breaks if it likes. A QEMU that was taken over could therefore choose which of blueVM's start
   errors appears, but it cannot add words of its own: the only message that takes some from there,
   `bad-config`, looks at what stands before the connection.
7. **Clipboard and microphone.** While the client runs, copied text and images are shared in both
   directions. Windows can also put its own text into Fedora's clipboard. The user can turn off one direction
   or both in `client.ini` (section 9). The client asks before it uses the microphone [F: 3.6].
8. **The build.** The owner compiles a program from an archive that nobody signed [F: 1.6]. The recorded
   checksum only detects a later change. The compile and the program run as the normal user.
9. **bluevm-host** gets one more fixed write. No user input reaches it, not even a user name; the bytes
   written are a constant; `systemd-tmpfiles` runs only with one fixed pair of arguments; the runtime file is
   created exclusively in a sticky directory (section 6.3); its content is never read, copied or logged. The
   root process does not import `lookingglass.py`. What it newly reads is listed in section 13.2.
10. **Protections left on**, as in FASE4 section 10 point 10: SELinux enforcing, Secure Boot, kernel
    lockdown, no module from outside Fedora's kernel. In Windows: Secure Boot, VBS, memory integrity.
11. **Log.** `looking-glass.log` lies in the user's cache folder with mode 0600. It is a new file at every
    start and cannot grow beyond 64 MiB (section 4.6). It holds hardware names, paths, and the name and UUID of
    the VM, but no picture and no clipboard content (inferred from the source's log calls; the trial used no
    clipboard).

---

## 11. Testing

All tests are synthetic: no real `/dev/shm`, no real client, no libvirt daemon, no root. The rules of FASE3
section 6.1 and FASE4 section 12.1 apply, with no skips.

### 11.1 Pure tests

**`tests/test_bluevm_lgshm.py` (L1).** `..._constants_match_profile` (also the texts of `SETUP_COMMAND` and
`KNOWN_VERSION`), `..._read_never_opens` (a `HostFS` whose `read_bytes` and `read_text` fail for the path),
`..._state_table` (every row of section 4.3 and each neighbour: size equal, one byte less, larger; mode 0660,
0664, 0644, 0600), `..._state_order` (two problems at once: the blocking one wins), `..._state_no_qemu` (QEMU as
owner, by its main group, by a further group, as "others", as root; with an ACL or an unknown account the rows
after `no-qemu` decide), `..._state_foreign` (another account's file with mode 0660, an ACL and the right label
is a warning; the same file with its own group and no ACL blocks), `..._is_prepared_strict` (each
single difference alone: owner root, another group, 0664, an ACL, two names, another label, categories),
`..._others_can_see`, `..._owner_name` (a name, and a uid without an account), `..._local_ids`,
`..._selinux_unreadable_is_enforcing`. The lookups of users and groups are replaced in tests. In
`tests/test_bluevm_util.py` the two new methods of `HostFS` join the confinement list, the call recorder and the
table of denied accesses; new there: `..._hostfs_getxattr_no_follow`, `..._hostfs_may_open`.
`HostAccessRecorder` refuses `os.access`, and `test_bluevm_hostrun_recorder_covers` has a line for it.

**`tests/test_bluevm_lookingglass.py` (L2a).** Tests of the probe and of the rules read the recorded files of
section 11.6 wherever one exists.

- Client: `..._find_order`, `..._find_ignores_relative_path`, `..._find_not_executable`,
  `..._parse_help_b7`, `..._window_title_is_no_version` (the table holds `Looking Glass (client)`),
  `..._other_versions_are_unknown` (`B8`, `B8-rc1`, `B7-895-432f4a0c`, `UNKNOWN`), `..._short_options_missing`
  (a table without `-p`: `client-unknown`), `..._short_options_enough` (a table with only the three that blueVM
  needs: no error), `..._syntax_error_is_bad_config`,
  `..._unreadable_settings_is_bad_config` (no table, last line `Loading config from: <path>`: the path of that
  line, and never `client-unknown`), `..._settings_folder_is_a_file`, `..._no_table_is_broken`,
  `..._no_version_line`, `..._probe_prints_nothing`, `..._probe_cannot_start` (the `OSError` of `popen` becomes
  `client-broken` with its text), `..._help_with_wrong_bytes` (bytes that are no UTF-8), `..._probe_accepts_255`,
  `..._probe_timeout_ends_child`, `..._probe_argv_is_help_only`, `..._detect_as_root_starts_nothing`,
  `..._detect_keeps_good_result`, `..._detect_asks_again_after_error` (an error, then a good answer from the
  unchanged file).
- Command: `..._argv`, `..._argv_never_has` (no `-C`, no `win:`, no word without a value),
  `..._argv_extra_args` (the options of the version's rules stand at the end; an unknown version has none),
  `..._endpoint_table` (empty, 127.0.0.1, 127.0.0.2, 0.0.0.0, an address of a local network, IPv6, a host name,
  no plain port, a socket, no port, 0 and 65536), `..._environ_cleaned`.
- Start and end: `..._defaults` (called as the GUI does it, without a `hostfs`, `environ` or `popen`),
  `..._open_order` (each problem alone and two at once), `..._refuses_root`,
  `..._refuses_remote`, `..._refuses_foreign_file`, `..._popen_arguments`, `..._stop_twice`,
  `..._stop_gives_up` (a child that ignores both signals: False after ten seconds of a fake clock),
  `..._way_from_live_xml` (stored and live XML differ: the live one counts), `..._opens_unknown_version` (the
  command has only `-f`, `-c` and `-p`), `..._opens_undefined_vm` (without a setup record that libvirt can
  read), `..._cannot_start` (each message names the file; without a limit for its log no client goes on).
- Messages: `..._screen_error_parts` (`title`, `text` and `log_lines` are apart; `.message` is the title and
  `.details` the text), `..._picture_way_table` (display present or not, each state of the record, none, a
  marker that is too new), `..._message_quotes` (what the client printed, the lines of its log too).
- Log file: `..._log_is_a_new_file` (mode, another inode at each launch, a link with that name is replaced and
  not followed, a process that still holds the old log cannot write into the new one), `..._log_limit` (a fake
  client that writes without end: the log stops at the limit and the client still runs).

**The same file (L2b).**

- Data: `..._clients_table`: `KNOWN_VERSION` is a key of `CLIENTS`, every code in the rules has a message or a
  status text, and no other module of blueVM contains the text of a rule or compares a version
  (`..._no_version_outside_clients` reads the sources).
- Records: `..._recorded_logs`: for every file of section 11.6 the last status, the outcome of
  `explain_exit()` with its exit code while the VM still runs, and "no message" once the VM is off. The
  statuses along the log of a Windows restart come in the recorded order.
- Status: `..._status_table` (every row, with and without an emulated display), `..._status_last_line_wins`,
  `..._status_keeps_previous` (not a `previous` of `starting` or `unknown`; `picture_seen` stays True),
  `..._status_without_log` (no file, one that cannot be read, an empty one, one without a version line:
  `starting`, or the code of `previous` when there is one), `..._session_without_picture` (`no-picture`, not `waiting`),
  `..._too_small_stands_before_format`, `..._too_small_ends_with_next_format`, `..._limits_come_from_caller`
  (`starting`, `waiting`, `reconnecting` and `no-picture` just below and at their limit; the times in the log do
  not matter), `..._unknown_version_ignores_log` (code `unknown`, `picture_seen` False),
  `..._version_comes_from_log` (the first line decides, a forged later one does not), `..._reads_only_two_parts`
  (a log of 5 MiB), `..._picture_seen`.
- Flood: `..._status_flood`. The line `Unhandled KVMFRecord type: 99`, 5,000 times and once until the log is
  full, replaces what follows `Guest Information:` in `b7-picture-closed.txt` (the client came first) and in
  `b7-picture-at-once.txt` (Looking Glass came first), and what follows `Format:`. The status is `waiting`,
  `unknown` and `connected`, each with no `previous` and with a `previous` of `starting`; a window that is closed
  then gives no message.
- End: `..._explain_exit_table` (exit codes 0, 1, 255, -11 and -15 for each log, VM on and off),
  `..._explain_exit_log_beats_code` (`Shutdown` with code 0; code 255 after the VM stopped),
  `..._explain_exit_vm_states` (`stopping` ends without a message, the reason "crashed" gives `vm-crashed`,
  libvirt silent), `..._end_without_version` (text without a version line, as a missing library leaves it:
  `client-broken` with that line; an empty log: the version of the probe), `..._start_error_order` (the lines of a
  password and of a refused connection together), `..._denied_in_a_later_line` (`Permission denied` in the line
  of `Failed to open:` and three lines later), `..._failed_window_is_no_closed_window` (`Disconnected` without a
  status line), `..._gave_up_after_status` (`LGMP_ERR_QUEUE_TIMEOUT` and `Unsupported frameType` with code 0; the
  same text before the last status line does not count), `..._closed_without_spice` (255 without `Disconnected`),
  `..._server_ended_not_last_line` (a line after `Shutdown`, exit code -11), `..._lines_run_together` (also a
  text behind `Shutdown` in its line), `..._full_log`, `..._unknown_version_end` (0 and 255 after more than five
  seconds: no message; sooner, or another code: `stopped-unexpectedly` with the sentence about the unknown
  version).
- Silent server: `..._start_limit`: a client whose last line stays `Connecting to socket ...` is ended with two
  signals after the limit and gives `spice-silent`. `..._start_limit_needs_proof`: these are left alone for hours:
  one that goes on after 14 seconds, one that stops at another line of its start, one that waits for Windows, both
  floods of `..._status_flood`, a full log, a text from Windows whose last line is `Connecting to socket`, and a
  client of an unknown version.
- Forged logs: `..._forged_log`: names from Windows with line breaks that hold every start error, `Shutdown`,
  `Disconnected`, `Looking Glass (B9)` and `Format:`. No start error comes from behind the first marker line,
  also when so many lines about the emulated display stand before it that it lies in neither part of the log,
  and no word of the forged text stands in a title, a text or a status. `..._forged_vm_name`: a VM name with line
  breaks that holds rows 9 and 10 of the start errors, an ` Error:` line and a `Loading config from:` line. It
  gives no `bad-config`. `..._log_lines` (the line that decided stands first, with its ` Error:` line, also when
  128 lines follow), `..._quote` (control characters, bidirectional overrides, line breaks, 300 characters).
- Texts: `..._every_code_has_next_step` and `..._works_without_picture` (section 4.7; every `way`),
  `..._no_forbidden_advice`: over all messages, gate and refusal texts, none contains "permissive",
  "setenforce", "setsebool", "semanage", "chcon", "disable Secure Boot", "copr", "rpmfusion", "kvm_hidden",
  "vendor_id" or a URL inside a translatable string.
- Rule: `..._should_auto_open_table`.

A small fake client, a script below `tmp_path` that runs with `sys.executable` (the only program the
isolation fixture allows), prints a help text or a log and ends with a given code. A real `Popen` is used
only for this script.

**`tests/test_bluevm_provisioning.py` (L2a).** `..._has_emulated_display` (`vga`, `none`, two video devices,
none at all).

**The same file (L4).** `..._gate_shared_memory_table` (every row of section 5.1 with title, status and
advice), `..._gate_shared_memory_order` (remote, then another running VM, then the file, each two at once),
`..._gate_owner` (an account with and without a name), `..._gate_not_in_direct_mode`,
`..._running_looking_glass_vms` (pairs of uuid and name; VMs that are off or in direct mode are left out),
`..._gate_second_running_vm` (the VM itself does not count), `..._gate_remote_info`,
`..._gate_finalized_says_no_picture` (in the states `missing`, `foreign` and `no-user`, and in `unprepared` only
when this user cannot open the file; never in `unknown`), `..._gate_others_can_see` (not for QEMU's own 0644
file; never together with the sentence before), `..._start_confirmation_order` (warnings with their advice, then
the recovery command, then the rest; the command ends within 18 lines of 72 characters),
`..._action_open_screen` (also for each read-only record), `..._action_shut_down` (state `running` only),
`..._shut_down_checks_marker`, `..._shut_down_confirmation`, `..._console_after_start`,
`..._finalize_warns_first` (`picture_seen` True, False and None, direct mode; the warning is the first of the
details), `..._texts_name_client_version`, and the existing pinned hint and tooltip texts. The same hint,
tooltips, actions and gate items are pinned in `tests/test_bluevm_setup_ui.py` and `tests/test_bluevm_wizard.py`,
so L4 changes these two files too.

### 11.2 Host operation (`tests/test_bluevm_lgsetup.py`, L3)

`..._golden_file` (exact bytes), `..._plan_fresh`, `..._plan_satisfied_any_size`,
`..._plan_shows_existing_file` (owner, group, mode, label; a name with control characters is printed safely),
`..._plan_keeps_a_prepared_file` (when only the lines are missing, whoever uses it), `..._owner_and_group` (the
user id of `qemu` and the group id of `wheel`, not the two the wrong way round),
`..._digest_equal_root_and_user`, `..._refusal_table`, `..._closed_lines` and `..._closed_shm` (what only root can
read is a note in the preview), `..._other_tmpfiles_entry_wildcard`, `..._other_tmpfiles_entry_no_file` (a name that
systemd passes over),
`..._change_ids` (every change of every plan fits `OPERATION_CHANGE_IDS["setup-looking-glass"]`),
`..._never_reads_the_file` (`HostWriter.state()`, `read()` and `copy_out()` fail for the path),
`..._new_inode` (a process that held the old file does not see the new one), `..._argv_exact`,
`..._tool_exit_65_undoes`, `..._wrong_label_undoes`, `..._no_content_in_backups` (a marker text in the old
file appears in no file below `/var/lib/bluevm` and in no log), `..._rollback`,
`..._rollback_while_in_use` (the preview shows the kept file as `ensure`), `..._rollback_of_a_kept_file` (it goes
with the lines, although the change found it prepared), `..._rollback_restores_older_file`,
`..._rollback_of_second_run` (the tmpfiles.d file belongs to the first record: the runtime file is prepared
again), `..._rollback_cannot_replace_it` (the old file stays and the record is closed),
`..._record_without_a_field` (a damaged record is reported as such),
`..._reboot_makes_file_again`, `..._crash_at_every_step` (`fakes.CrashMatrix`),
`..._crash_then_rollback` (at every point, with and without a restart in between),
`..._crash_of_the_rollback_too` (two crashes, the second while the file is made again), `..._name_taken_meanwhile`
(another program takes the name between the removal and the new file), `..._command` (the whole command as
the other modules name it: `sudo bluevm-host setup-looking-glass`). In
`tests/test_bluevm_hostrun.py`: `systemd-tmpfiles` with any other argument is refused (`--remove`, `--clean`, a
second file, `--prefix=/`, no file). In
`tests/test_bluevm_tooltranscripts.py`: 18 recorded answers of the real tool (`tmpfiles-shared-memory.json`).

### 11.3 Fakes (L3's section of `tests/bluevm_fakes.py`)

- `FakeTmpfiles`, registered as `SIMULATORS["systemd-tmpfiles"]`: reads the given file; handles exactly `f` and
  `t`; creates or corrects; exit 65 for an unknown user or group without creating the file; refuses anything
  that is not a regular file; every other argument or line type is an error of the test. Its answers are those of
  the real tool, recorded as root in a Fedora 45 VM [F: 4.8].
- `reference_host()`: `/dev/shm` with mode 1777, the user `qemu`, the group `wheel`, and `systemd-tmpfiles` in its
  fixed list of installed tools, because the step and check #15 look for it.
- `FakeNSS` gets `user_by_name()` and maps `qemu` and `wheel` to the ids of the test process, so ownership
  checks stay real without root.
- `FakeXattrs` knows only `security.selinux` today. It also answers `system.posix_acl_access`, with "no ACL"
  unless the test gave one, and `make_env()` hands it to `HostFS` too.
- `STEP_SAMPLES["shared-memory"]`: the JSON of such a step in a record.
- `simulate_reboot()` gets one more entry in `REBOOT_RULES`: `/dev/shm` is emptied, then the lines of our
  tmpfiles.d file run, if that file still exists.

### 11.4 GTK tests

Names follow the rule for GTK test files (`test_bluevm_*_ui.py`). New stand-ins: `FakeDomain` gets the
console setting, a cache folder and "state-changed"; the fake config gets per-VM settings; the fake
connection manager gets `conn-added`, `vm-added` and `vm-removed`.

- **No hidden text (L5).** `FakeErr` in `tests/bluevm_gtkstub.py` fails the test when a visible text of a
  virt-manager dialog has more than 512 characters: both texts of `show_err()`, `val_err()`, `show_info()`,
  `yes_no()`, `ok_cancel()` and `warn_chkbox()`. The `details` of `show_err()` are not visible, so a test that
  looks for a next step never looks there. The stand-in for `vmmBlueVMConfirm` records title, text and log
  lines apart, with whether the expander is closed, and fails when the title has more than 512 characters.
- **`test_bluevm_wizard_ui.py` (L5):** `..._error_dialog`: the real `show_error()` puts `text` into the visible
  label and `log_lines` only into the closed expander, below the warning and in a scrolling box with a largest
  height; without lines there is no expander; "Close" has the first focus; it returns at once.
- **`test_bluevm_screen_ui.py` (L5):** `..._open_from_tab`, `..._open_from_menu_none_one_many`,
  `..._console_setting_table` (every row of section 7.4, also a blueVM that was closed while the client ran, and
  an old waiter that comes back while a newer VM screen runs or is being started: the setting stays 0 and no
  message appears), `..._already_open_yes_no`, `..._already_open_means_the_process` (the client has ended, the
  waiter has not come back: no question), `..._cannot_close`, `..._error_shows_once`, `..._exit_messages`,
  `..._mismatch_is_no_dialog`, `..._every_message_is_complete` (every code with each `way`, a quoted line of
  200 characters, the longest path of the guide and the sentence for opening automatically: the owner sees the
  whole text), `..._confirmations_are_complete` (Start with the warnings of section 5.1, and Finalize with
  both installation drives and without a picture: every paragraph is visible, in the order of sections 5.1 and
  5.3), `..._status_timer_only_when_visible`, `..._status_seconds` (a new code starts the time again),
  `..._start_opens_console_only_when_wanted`, `..._finalize_gets_picture_seen`, `..._shut_down_confirms`,
  `..._cleanup_keeps_client`.
- **`test_bluevm_autoopen_ui.py` (L6):** `..._opens_on_transition`, `..._ignores_first_sight`,
  `..._ignores_state_change_without_transition`, `..._switch_off`, `..._direct_mode`,
  `..._not_finalized`, `..._remote`, `..._one_message_per_start`, `..._no_second_client`,
  `..._default_from_schema`.
- **`test_bluevm_ui.py`:** the pinned menu test goes from three to four items (L5). `test_bluevm_ui_menu()`
  calls the real `setup_menu()`, which starts the observer from L6 on. So L6 replaces
  `vmmBlueVMAutoOpen.start` in that test by a recorder and checks that it got the manager window exactly once;
  the observer itself is tested only in `test_bluevm_autoopen_ui.py`.

### 11.5 Mutation checks

Each slice proves that its tests fail when one of these is put into the code:

| Slice | Mutants |
|---|---|
| L1 | `<` against `<=` in the size rule; `unprepared` or `foreign` treated as `prepared`; ACL ignored in `is_prepared()`; QEMU's further groups ignored; blocked label ignored; an unreadable SELinux state taken for permissive; `stat` instead of `lstat` |
| L2a | probe with `--version`; `B7-895` accepted as B7; `Looking Glass (client)` taken for the version; a missing table reported as `client-unknown`; root check after the probe; an error result kept; the `OSError` of the probe not caught; `0.0.0.0` accepted; `-C` or `win:fullScreen` added; `shell=True`; environment not cleaned; log opened with `O_TRUNC` instead of a new file; no size limit; `restore_signals` left out; only one SIGTERM; stored instead of live XML; a client of an unknown version refused; no VM screen without a setup record; the size of the memory file compared with the VM's; the lines of the log not quoted |
| L2b | start error searched in the whole log, or also in its last part; rows 1 and 3 of the start errors swapped; row 7 without its second text; row 8 without its first; `Starting session` counted as `connected` or as `waiting`; exit code 255 shown as an error; rules 5 and 6 swapped; rule 6 without the condition "a status line exists", without `gave_up`, or only with `Disconnected`; `gave_up` searched before the last status line or in lines of other files; no `START_LIMIT`; `START_LIMIT` for every client that is still `starting`, or without the look for `start_end`; the first part not asked when the last one has no line of the status table; a `previous` of `starting` kept; rows 9 and 10 searched in the whole start part; row 5 only within one line; a log without a version line taken for an unknown version; time taken from the log; `stopping` treated as running; a quoted part without `quote()`; only the last 40 lines without the one that decided; the way +W the same for all five; `should_auto_open` without `was_active` |
| L2c | a rule of B7 used for a log of B8 and the other way round; one of the four extra options left out; the table of the installed client instead of the one that the log names |
| L3 | file created without `O_EXCL`; old file kept; label not checked; content copied into the backup; size added to the digest; `/etc/tmpfiles.d` as target; exit 65 ignored; class missing in `OPERATION_CHANGE_IDS`; the exact rule for `systemd-tmpfiles` removed; the ids of `qemu` and `wheel` swapped, or the group of `qemu` taken for its user; no step in the plan when only the lines are missing |
| L4 | WARNING and ERROR swapped for `missing` and `bad-label`; item also in direct mode; the VM counted as its own second VM; the file asked before the other running VM; the sentence for a finalised VM left out, or added in every WARNING state; the advice left out of the Start confirmation; the recovery command after the rest; no warning before finalising without a picture, or that warning at the end; `shut_down()` without the marker check |
| L5 | console setting not switched off, or not put back, or put back by the waiter of an older session; second client without a question, or after a failed close; message after a normal shutdown; `show_err()` instead of `show_error()`; log lines in the visible text; expander open at the start |
| L6 | opens for a VM that already ran; ignores the switch; ignores the emulated display |

### 11.6 Recorded logs as test data

The files below `tests/data/bluevm/lookingglass/` are logs of the real client B7 from the trial, whole and
unchanged. "Record" names the run in the trial, for whoever holds the transcripts. L2a adds the first group and
L2b the others. They hold no private data: the runs used a throwaway container with the user `tester`, a VM
called `testvm` and a UUID of zeros; the only text from the reference PC is the name of its processor. L2a
searches them once more for user names, home folders, UUIDs, MAC addresses and host names before it adds them.

Output of `--help`:

| File | Record | Exit | Proves |
|---|---|---|---|
| `b7-help.txt` | 03-help/01-plain | 255 | version, option table, no error |
| `b7-help-syntax.txt` | 03-help/ini-no-section | 255 | `bad-config`, line and path |
| `b7-help-unreadable.txt` | 03-help/ini-not-readable | 255 | `bad-config`, "cannot read", path |
| `b7-help-folder.txt` | 03-help/config-folder-is-a-file | 2 | `bad-config`, path in the line |
| `b7-library-missing.txt` | 02-runtime/03-without-nettle3.10 (what it wrote to stderr) | 127 | `client-broken` with this one line; as the log of a start: rule 3, `client-broken` |

Starts that fail; the status stays `starting`:

| File | Record | Exit | Outcome while the VM runs |
|---|---|---|---|
| `b7-spice-refused.txt` | 05-spice/01-no-server | 255 | rule 4, `spice-refused` |
| `b7-spice-password.txt` | 05-spice/10-password | 255 | rule 4, `spice-password`, although the text of `spice-refused` is there too |
| `b7-spice-encrypted.txt` | 05-spice/13-server-needs-TLS | 255 | rule 4, `spice-settings` |
| `b7-spice-silent.txt` | 05-spice/07-wrong-port-silent | -15 | `START_LIMIT`, then rule 1, `spice-silent`. Its last two lines are the answers to the two signals, so the test of the limit uses the log up to `Connecting to socket` |
| `b7-shm-missing.txt` | 05-shm/01-missing | 255 | rule 4, `shm-missing`, not `bad-config` |
| `b7-shm-denied.txt` | 05-shm/14-not-readable-mode-000 | 255 | rule 4, `shm-denied` |
| `b7-shm-empty.txt` | 05-shm/02-empty | 255 | rule 4, `shm-empty` |
| `b7-shm-tiny.txt` | 05-shm/04-100-bytes | 255 | rule 4, `shm-empty`, after a SPICE connection |
| `b7-no-display.txt` | 04-window/04-no-WAYLAND_DISPLAY | 255 | rule 4, `no-display` |
| `b7-wrong-display.txt` | 04-window/06-wrong-WAYLAND_DISPLAY | 255 | rule 4, `no-display`, although `Disconnected` is the last line |
| `b7-no-renderer.txt` | 04-window/20-no-EGL-vendor | 255 | rule 4, `no-renderer`, although `Disconnected` is the last line |
| `b7-wrong-key.txt` | 04-window/14-ini-wrong-key | 255 | rule 4, `bad-config`; the reason stands 130 lines before the end |
| `b7-settings-unreadable.txt` | 04-window/10-ini-not-readable | 255 | rule 4, row 10, `bad-config` |

Clients that started:

| File | Record | Exit | Last status | Outcome while the VM runs |
|---|---|---|---|---|
| `b7-waiting-closed.txt` | 07-end/05-waiting-close-button | 255 | `waiting` | rule 6, no message |
| `b7-waiting-no-spice.txt` | 04-window/16-ini-spice-off | 255 | `waiting` | rule 6, no message, without `Disconnected` |
| `b7-waiting-server-ended.txt` | 05-spice/20-QEMU-quits-1 | 255 | `waiting` | rule 5, `connection-lost` |
| `b7-server-ended-line-after.txt` | 05-spice/31-moving-pointer-SIGKILL-1 | 255 | `waiting` | rule 5, although `Shutdown` is not the last line |
| `b7-server-ended-crash.txt` | 05-spice/31-moving-pointer-SIGKILL-2 | -11 | `waiting` | rule 5, although the client crashed at its end |
| `b7-picture-taken-over.txt` | 08-two/01-same-SPICE-with-pictures-first | 0 | `connected` | rule 5, `connection-lost`, with the exit code 0 |
| `b7-picture-closed.txt` | 07-end/13-pictures-close-button | 0 | `connected` | rule 6, no message |
| `b7-picture-at-once.txt` | 08-two/05-close-then-open-second | 0 | `connected`, never `waiting`: Looking Glass ran already | rule 6, no message |
| `b7-no-picture.txt` | 06-sender/12-session-without-pictures-client-first | 0 | `no-picture` | rule 6, no message |
| `b7-too-small.txt` | 06-sender/11-first-picture-too-big | 0 | `too-small` | rule 6, no message |
| `b7-mismatch.txt` | 06-sender/16-KVMFR-19-host-first | 255 | `mismatch` | rule 6, no message |
| `b7-windows-restarts.txt` | 06-sender/51-Windows-restarts-none | 0 | `connected`; before it `waiting`, `no-picture`, `connected`, `reconnecting`, `no-picture` | rule 6, no message |
| `b7-unknown-picture.txt` | 06-sender/52-unknown-kind-of-picture | 0 | `no-picture` | rule 7, `stopped-unexpectedly` |
| `b7-queue-timeout.txt` | 06-sender/17-client-stands-still-1.5-s-1 | 0 | `connected` | rule 7, `stopped-unexpectedly` |
| `b7-names-with-line-breaks.txt` | 06-sender/20-names-with-line-breaks | 0 | checked by `..._forged_log` | no message, and no forged word anywhere |

L2c adds files of B8-rc1 in the same way (section 20.8).

---

## 12. Slices

| # | Slice | Files (owner) | Depends on | Done when |
|---|---|---|---|---|
| L0 | Build by the owner, no code | none; the result goes into section 15 (HL-1) | nothing: no VM, no VFIO. In a container it is done (section 8.2) | the commands of section 8.2 gave a client on the owner's own computer that names itself B7 and opens its window; or O-L1 is asked again |
| L1 | Shared memory facts | `lgshm.py`, `test_bluevm_lgshm.py`; the two methods in `hostfs.py` and their cases in `test_bluevm_util.py`; `HostAccessRecorder` in `bluevm_fakes.py` and its line in `test_bluevm_hostrun.py` | S1, S2 (done) | every state of section 4.3 has a test; no test or code path reads the content |
| L2a | Client: find, probe, address, command, start, stop, log file | `lookingglass.py`, `test_bluevm_lookingglass.py`, `tests/data/bluevm/lookingglass/`; in `provisioning.py` only `has_emulated_display()`, with its test in `test_bluevm_provisioning.py` | L1; W5, which changes `provisioning.py` now | sections 4.2, 4.4, 4.5 and the start half of 4.6 pass with the fake client and the recorded help texts of section 11.6 |
| L2b | Client: rules, status, end, messages, rule for opening automatically | taken over from L2a: the files of the client | L2a | the rest of section 4.6, 4.7 and 4.8 pass, all recorded logs and the forged ones included; every message has a next step that works without a picture |
| L2c | The rules of B8 | taken over from L2b: the files of the client; from L1: `KNOWN_VERSION` and `others_can_see()` in `lgshm.py`, `test_bluevm_lgshm.py`; from L4: the texts and the start gate in `provisioning.py`, `test_bluevm_provisioning.py`; from L5 and L6: the label `display-lg-prereq` in `bluevm-wizard.ui`, `test_bluevm_wizard_ui.py`, `test_bluevm_setup_ui.py`, `test_bluevm_screen_ui.py`; from L8: the guide and the documents | L2b, L4, L5, L6, L8. When the owner chooses B8 before L8 has begun, L2c comes first and L8 writes the guide for B8. Never at the same time as L9. And the owner answers O-L1 with B8, or a final B8 exists, whose texts are first compared with section 20 | section 20 passes with recorded logs of that version; the tests about the rules of B7 pass unchanged, and of the other tests only those change that section 20.8 names |
| L3 | Host operation | `lgsetup.py`, `test_bluevm_lgsetup.py`; the closed lists of section 13.2 in `hostrun.py`, `hostwrite.py`, `txn.py`, `hostclient.py`, `setupcheck.py`, the policy file and their pinned tests, which section 13.2 names, with `test_bluevm_setupcheck.py` and `test_bluevm_hostflow.py`; for the coordinator, lines in `hostcli.py`, `txn.STEP_KINDS` and `bluevm_fakes.py` | L1, S2 and S3 (done), S9; after S12, so that the flow test and the read-only matrix exist | `setup-looking-glass --dry-run`, apply, satisfied, rollback and reboot pass in the fake host; all Phase 4 tests pass |
| L4 | Readiness and model | `provisioning.py`, `test_bluevm_provisioning.py`; the texts, actions and gate items that `test_bluevm_setup_ui.py` and `test_bluevm_wizard.py` pin | L1, L2a, W5. Not at the same time as another slice in `provisioning.py` | sections 5.1, 5.3 and 5.4 pass; direct mode changes only by the "Shut Down..." action, the tooltips and the order of the Start confirmation |
| L5 | VM screen in the GUI | `screen.py`, `test_bluevm_screen_ui.py`; `setup.py`, `bluevm-setup.ui`, `menu.py`, `show_error()` in `wizard.py`, the label in `bluevm-wizard.ui`, `bluevm_gtkstub.py`, `test_bluevm_gtkguard.py`, `test_bluevm_wizard_ui.py`, `test_bluevm_ui.py`; taken over from L4: `test_bluevm_setup_ui.py` | L2b, L4, W4 (done), W5. Before or after S10, never at the same time | the buttons and the menu item work with the fake client; the console rule of section 7.4 passes; every message and confirmation is shown completely; the worker registry has the names of section 7.7 |
| L6 | Opening automatically | `autoopen.py`, `test_bluevm_autoopen_ui.py`, the settings schema; taken over from L5: `setup.py`, `bluevm-setup.ui`, `menu.py`, `bluevm_gtkstub.py`, `test_bluevm_gtkguard.py`, `test_bluevm_setup_ui.py`, `test_bluevm_ui.py` | L5 | opens once on a real change to running, never otherwise; the switch works; `glib-compile-schemas --strict` passes |
| L8 | Guide and documents | `docs/PANDUAN-LOOKING-GLASS.md`, the other documents of section 3, one line in `virt-manager.spec.in` and its check in `test_bluevm_registration.py` | L0, L3, L5, L6, W6, S11 | the guide leads from nothing to a running VM screen; PROGRESS says "passes synthetic tests", not more |
| L9 | Results from the reference PC | test data and texts of L2a and L2b, PROGRESS, section 15 | the hardware run, and O-L9 answered before it | logs of a real Windows session join the test data; measured values are recorded; the owner decides O-L3 |

There is no L7. A check of USB devices in the start gate is a later item (section 18).

**Order.** L1, then L2a, L2b, L4, L5, L6 one after the other. No slice waits for a trial of the owner: the test
data come from the trial in containers. The owner can do L0 at any time; only the guide (L8) waits for it. L3
runs beside L2a to L6, after L1 and S12. L8 comes when L3 and L6 are merged, then the hardware run, then L9.
L1 can start now, L2a after W5; L3, L5 and L8 also wait for the W and S slices named. L2c is no part of
v1 as long as the owner has not chosen B8.

**Ownership.** No two slices own a file at the same time. Where the table says "taken over", the later
slice starts only after the earlier one is merged. As in FASE4 section 13, the coordinator adds the lines
of the shared registries when a slice is merged: the `meson.build` lists, the POTFILES block,
`SUBCOMMANDS`, `STEP_KINDS` and the sections of `bluevm_fakes.py`. The slice names its lines in its
hand-over. All other lists of section 13.2 are changed by L3 itself.

**Gate for every slice with code:** the gate of FASE4 section 12.6, plus the slice's row of section 11.5.

---

## 13. Changes to the existing designs

The slice that changes the code also changes the named section of the design document, in the same commit.

### 13.1 Phase 3 ([FASE3-WIZARD.md](FASE3-WIZARD.md))

| Section | Change | Slice |
|---|---|---|
| 4.5 stages and steps | help of `lg-host` and `lg-client`. No new step, no new record version | L4 |
| 4.6 evaluation and actions | helper `has_emulated_display()` (L2a); actions `open-screen` and `shut-down`; the tooltip "Shut down Windows first ..." of finalize and restore-display; `evaluate(..., client=None)`; field `console_after_start`; the hint without "stays black" | L2a, L4 |
| 4.7 start gate | item `start-shared-memory`, `running_looking_glass_vms()` | L4 |
| 4.8 lifecycle actions | `shut_down()` next to `force_off()` | L4 |
| 4.12 and 5.6 confirmations | Start: warnings with their advice first, directly followed by the recovery command. Finalise in Looking Glass mode: two more lines, `picture_seen`. Shut Down | L4 |
| 5.1 entry points | fourth menu item | L5 |
| 5.2 import rules | one more module and seven more names in the worker registry | L5 |
| 5.3 wizard window | text of `display-lg-prereq` | L5 |
| 5.5 "After a successful start" | the console opens only when `console_after_start` is True, and gets its automatic connection back before (section 7.4) | L5 |
| 5.7 errors | `vmmBlueVMConfirm.show_error()` | L5 |
| 5.8 Setup tab | five new widgets | L5, L6 |
| 6.6 GTK tests | menu test with four items; new stand-ins; the limit of 512 characters; registry | L5, L6 |
| 9 item 7, 11 (O-W5), 12 | point to sections 15 and 16 here | L8 |

W5 need not wait: it can be finished as designed, and L4 and L5 change it afterwards.

### 13.2 Phase 4 ([FASE4-BLUEVM-HOST.md](FASE4-BLUEVM-HOST.md)), all by L3 unless noted

The names and numbers are those of the code of S1, S2, S3, S6 and S8. A row with (†) belongs to a slice that is
not merged yet (S4, S5, S7, S9, S12) or counts entries that these slices can still add; L3 takes its names and
numbers from the code that it finds.

| Section | Closed list | New entry |
|---|---|---|
| 1.1, 1.2 | file lists | `lgsetup.py`, `lgshm.py`, `test_bluevm_lgsetup.py`; by L1 the two methods of `HostFS` |
| 2.1 | `HostEnv`, field `nss` | `user_by_name(name)` in `hostrun.SystemNSS` and `FakeNSS`: `(uid, primary gid)` of the user, or None when there is none, with the tripwire check of the other two lookups and an entry in `fakes.HOST_DEFAULTS`. The tmpfiles.d line names the user `qemu`, and today only a uid can be looked up. The group comes from the existing `group("wheel")` |
| 3.2 | commands, `hostcli.SUBCOMMANDS` | `"setup-looking-glass": ("virtinst.bluevm.lgsetup", "setup_operation")` |
| 3.3 | arguments | none |
| 3.9 | what needs root | the operation; not its `--dry-run` |
| 4.2 | checks | no new check (section 5.2). In check #15, `setupcheck._TOOL_USES`: the new line `"systemd-tmpfiles": ("systemd", ("setup-looking-glass",))`, and the operation joins the line of `restorecon`, which labels the tmpfiles.d file. Test: the tool lists in `test_bluevm_setupcheck.py` |
| 5.1 | `hostrun.TOOLS`, `Runner.authorize()` | `systemd-tmpfiles`, with an exact rule like the one for the hook: it runs only as a changing call and only with the arguments `--create` and `/usr/local/lib/tmpfiles.d/bluevm-looking-glass.conf`. Today `authorize()` compares only which program runs; one wrong call of this one could create, relabel or delete any path. Default time limit. The text list "Changing calls" gets the same line. Tests: `test_bluevm_hostrun_tools`, and `test_bluevm_hostrun_template_timeouts`, which calls every tool with `--version` and needs the two real arguments for this one |
| 5.2 | `hostwrite.WRITE_ALLOWLIST` | four entries, 21 instead of 17 (†): `/usr/local/lib/tmpfiles.d` (mkdir, rmdir); the file in it (write, remove); `/usr/local/lib/tmpfiles.d/.bluevm-bluevm-looking-glass.conf.*.tmp` (remove), the temp file of a write that a crash cut short, which systemd does not read because its name does not end with `.conf`; `/dev/shm/looking-glass` with two operations of its own (section 6.3). Test: `test_bluevm_hostwrite_allowlist_is_fixed` |
| 5.3 | `Change.kind`, `Change.action` | kind `shared-memory`; action `ensure` in the plan, also for a prepared file that stays. In the preview of an undo `ensure` means "stays as it is", as for the other steps, and is used for a runtime file that is in use |
| 5.3 | operations whose digest must be equal for the preview and the root run | `setup-looking-glass` joins that test (†) |
| 5.4 | `txn.STEP_KINDS` | `"shared-memory": "virtinst.bluevm.lgsetup:SharedMemoryStep"`, and a sample in `fakes.STEP_SAMPLES`. Not in `BOOT_KINDS` |
| 5.5 | `txn.OPERATION_CHANGE_IDS` | `"setup-looking-glass"` with the three ids of section 6.2. Without this class `txn.apply()` refuses to run the operation, and a damaged record of it would block the emergency exits too. With it only the emergency exits stay free: an open or damaged record still blocks every other change, `setup-vfio` and `install-hooks` included, as every such record does, until it is closed (an open one with `rollback` or `--abandon`, a damaged one with `--abandon`). Not in `EMERGENCY_EXITS` |
| 5.6 | record validation | follows from the lists above. The fields `mode`, `uid`, `gid` and `size` have fixed types in every step record; the label gets a field name of its own |
| 9.1 | polkit actions, equal to `SUBCOMMANDS` | `org.bluevm.host.setup-looking-glass`, `auth_admin`: ten actions. Test: the policy test in `test_bluevm_registration.py`, which on main only asks that every subcommand has an action, and from S9 on `test_bluevm_policy.py`, which asks that both sets are equal (†) |
| 9.2 | `hostclient.SUBCOMMAND_ARGS`, `GUI_ACTIONS` (†) | `{}`; `False`. No check result names the command, so no "Fix..." button can appear. So the message for a user without root does not say "or use blueVM" (FASE4 section 3.4, step 7) |
| 10 point 3 | table "Every input the root process reads" | three rows: (1) the lines of all tmpfiles.d files: read as text, only the type and path fields are compared, nothing of them is executed or written; (2) the ids of the user `qemu` and the group `wheel` from the name service: integers, a missing name is a refusal; (3) type, owner, mode, size, label and ACL of `/dev/shm/looking-glass`, a file in a folder that everybody can write to: compared with constants, never the content. What is shown of them goes through `printable()` |
| 10 point 4 | commands | the exact rule of 5.1 |
| 10 point 5 | writes | the two narrow methods for `/dev/shm` |
| 10 point 6 | foreign files are never removed without the marker | one exception, this path only: a regular file named `/dev/shm/looking-glass` is removed without a marker. The plan shows its owner, group, mode and label, and the root process checks again that nobody has it open |
| 10 point 10 | protections left on | stays true |
| 11.1, 11.4 | meson list, POTFILES | two modules in the meson list; in POTFILES only `lgsetup.py`, because `lgshm.py` has no text for the user |
| 11.3 (and 1.3) | lines in `virt-manager.spec.in` | one `%doc` line for the guide (L8) |
| 11.6 | what stays after uninstalling, `txn.MANUAL_REMOVAL` | the command of section 6.4. Test: `test_bluevm_txn_abandon_manual_removal` |
| 12.2, 12.3, 12.5 | fakes, test files, read-only matrix | section 11; one more row in the matrix and the operation in the flow test, `tests/test_bluevm_hostflow.py` (†); by L1 the additions to `test_bluevm_util.py` |
| 14 | checklist, parts A to J | a new last part K with HL-2 and HL-3 |
| 15 (DV-21), 17 (O-20), 7.7 | host input | answered by L-D16: the guard stays as it is |
| 16 | simulated behaviour and its hardware item | `FakeTmpfiles`: HL-2 |

The code of the hook (section 7) does not change.

### 13.3 ARSITEKTUR, ROADMAP and PROGRESS, by L8

- "Keputusan teknis", row "Tampilan VM": B7 on both sides, client built by the owner.
- "Komponen": in the row `bluevm-host`, "modul KVMFR" becomes the shared memory file of Looking Glass; the
  row "Looking Glass (client, host, KVMFR)" loses KVMFR.
- "Alur saat VM dinyalakan": step 2 checks the shared memory file, not "Looking Glass siap"; step 6 is
  true for a finalised VM while a blueVM window is open.
- "Hardware acuan", the notes on Looking Glass and on Secure Boot: kvmfr is a later option (O-L3).
- "Risiko dan mitigasi": the open faults of B7 and the owner's answer to O-L9.
- "Penyimpangan dari ROADMAP": the deviations of section 14.
- "Kontrak helper host dan akses file host": ten polkit actions instead of nine; the two new read methods of
  `HostFS`; the one file that is removed without a marker.
- "Aturan modifikasi kode", table of code locations: `lgshm.py`, `lookingglass.py`, `lgsetup.py`,
  `screen.py`, `autoopen.py`.
- ROADMAP Fase 5, item on KVMFR: marked as a later option, only after the owner agreed to O-L3.
- PROGRESS, open item "Audio Looking Glass B8": answered for the client by the option `spice:usbAudio=no` of
  section 20; it stays open until B8 is used with a real Windows.

---

## 14. Deviations from ROADMAP and ARSITEKTUR

1. **DL-1: KVMFR is not in v1.** ROADMAP Fase 5 item 4 plans the kernel module with bluevm-host loading it.
   v1 uses the plain file. Reasons in L-D5, later way in section 18, decision O-L3.
2. **DL-2: bluevm-host prepares a shared memory file** instead of a module: one operation that no document
   planned.
3. **DL-3: upstream's documented tmpfiles line is not used**, because it does not work with SELinux
   enforcing [F: 4.6]. The guide explains why ours differs from the page of Looking Glass.
4. **DL-4: the file lies in `/usr/local/lib/tmpfiles.d`**, not in `/etc` like the other files of
   bluevm-host [F: 4.11].
5. **DL-5: the start gate does not ask for "Looking Glass siap"** (ARSITEKTUR, start flow step 2). It checks
   the shared memory file and mostly warns, because Windows is installed without Looking Glass.
6. **DL-6: blueVM opens the client only for finalised VMs and only while a blueVM window is open** (start flow
   step 6).
7. **DL-7: one upstream file gets a marked block**, the settings schema. FASE3 decided "no upstream change"
   for the wizard (W-D11); the per-VM switch has no better place.
8. **DL-8: the owner builds the client.** ROADMAP only says "deteksi". No package exists to point to.
9. **DL-9: direct mode gets no input path of its own.** O-W5 of Phase 3 expected one from Phase 5. On this PC
   it would need a second keyboard and mouse that only the VM uses [F: 8.4]. Direct mode keeps the emulated
   display and the console window (W-D17) until the owner decides O-L6.

---

## 15. What only real hardware can show

None of this is proven by the tests or by the trial in containers. PROGRESS records each item with versions and
date.

- **HL-1 needs neither a VM nor VFIO and comes first (L0).** All others belong to the hardware run after L8.
- **O-L9 is answered before that run, and in any case before "Open VM Screen" is pressed for the first time
  with a real Windows.** With "no" the items about the VM screen are left out (HL-5, HL-7 to HL-9, HL-11,
  HL-12, HL-14 and HL-19): the owner does not press "Open VM Screen", does not finalise the VM, and removes
  the client if it is already built (section 8.2).

| # | Question | How | If it fails |
|---|---|---|---|
| HL-1 | A container has shown that B7 builds with the commands of section 8.2, except that two parts without an effect were still in them (section 8.2), and that its window opens with a title bar on GNOME Shell 51.2 without a graphics card. Is that also true on the owner's own desktop, with exactly these commands, GNOME Shell 51.0 and the driver of the integrated GPU? **Answered on 23 December 2026: yes.** Exactly these commands ran in a new container, and the program was copied to the PC. Its window opens there with the title bar of libdecor, drawn by the integrated GPU (EGL 1.5, radeonsi, Mesa 26.2.3), and the line `The host application seems to not be running` comes after 0.16 s [F: 1.8] | L0: the owner runs the commands and the window test, and keeps their output | O-L1 again; section 20 holds what B8 needs. The one-line source change for nettle 4.0 [F: 1.9] helps only when `nettle3.10` is the problem |
| HL-2 | Does `setup-looking-glass` give the owner, mode and label of section 6.5, at once and after a restart? Does no line of the journal name the file? The two lines of section 6.1 did this in a Fedora 45 VM [F: 4.8]. **On the PC, 23 December 2026:** the command, run as root, made the file anew with exactly this owner, mode and label, and a second run said "Nothing to do." After a restart it was right in a VM; the PC has not been restarted since | part K of FASE4 section 14: `ls -lZ /dev/shm/looking-glass`; `journalctl -b -t systemd-tmpfiles`, which is never empty: Fedora has two "Duplicate line" messages of its own there [F: 4.9] | rollback; back to section 6 |
| HL-3 | Does a VM start with the prepared file, without an SELinux denial, and does the file then have 32 MiB and the same owner, mode and label? **Answered on 23 December 2026: yes**, with Windows and the NVIDIA card | start; `ls -lZ`; `sudo ausearch -m AVC -ts recent` | rollback; the VM then starts as before Phase 5 |
| HL-4 | Does `hostinspect.holders()` see QEMU and the client as users of the file, and is the command then refused? | with the prepared file it says "Nothing to do.", so first `rollback`; then start the VM, for which QEMU makes the file, and run the command while it runs | harmless (section 6.3); correct the check |
| HL-5 | Before finalisation: does the Setup tab say "Windows sends its picture to the VM screen", does the window then show the display of the NVIDIA card, and at once when Looking Glass already runs in Windows? Does ScrLk+V switch to the emulated display and back? How often does Windows answer without sending a picture? After finalisation: are the desktop, the sign-in and the lock screen visible? | steps `lg-client`, `test-display`. The words in the Setup tab count together with a look at the window, never the window alone. Open and close the VM screen ten times and note each `no-picture` | Restore Setup Display. When `no-picture` comes often: correct its text (section 4.7) |
| HL-6 | Which rates does Windows offer on the second cable, and does the display stay when the monitor shows Fedora? | Advanced display; then switch the monitor's input | a dummy plug that lists 1080p at 144 Hz (O-L7) |
| HL-7 | What does the client write with the real program in Windows, which the trial did not have? Behaviour at: Windows shutdown, restart, Force Off, closing the window, Connect in the console, closing blueVM, logging out of Fedora. Does the screen open by itself after Start, Run and `virsh start`, once? | do each, keep the logs | correct section 4.6; L9 |
| HL-8 | ScrLk, GNOME's question, Alt+Tab, Windows key, pointer at the edges, the size and focus of a new window | by hand | text in the guide |
| HL-9 | Sound, microphone, copy and paste in both directions | steps `test-audio`, `test-clipboard` | guide; FASE3 profile unchanged |
| HL-10 | One added USB device, for example a game controller, works, and Fedora's keyboard and mouse stay in Fedora | add it with the VM off | remove the device |
| HL-11 | `UPS`, `FPS` and frame times at 1920x1080 and the highest rate, three loads | section 2.3, with its rule | a lower rate in Windows; then section 18, O-L3 last |
| HL-12 | Latency from click to picture, compared with the monitor directly on the NVIDIA card. First: does the mouse stay captured, and does Fedora keep its session in order, when the monitor's input is switched? | section 2.3 step 5 | recorded as measured or "not measured" |
| HL-13 | Does Windows load the IVSHMEM driver with Secure Boot and memory integrity on, and are there events 3076 or 3077? | Device Manager; Event Viewer | stop, record; no workaround |
| HL-14 | What does the console window show after finalisation? | open it | correct the text of section 5.4 |
| HL-15 | What happens to the VM and the picture after the computer slept, and after an hour with the monitor off? | **Save all work first, in Fedora too.** The VM may have to be forced off afterwards, and the computer may need a restart | the warning in the guide stays |
| HL-16 | With a display on the NVIDIA card: does the computer still start its own picture on the integrated GPU? | restart with the second cable in | BIOS setting; `start-boot-vga` reports it |
| HL-17 | Does the mouse still work in the console window after the guest tools, after the NVIDIA driver, and after the second display is switched on [F: 3.10]? If not: does it work in "Open VM Screen" after the clicks of section 9 step 1 (OK in both boxes, ScrLk, Allow, ScrLk again)? | try it after each of the steps 1, 2 and 3 of section 9. Without these clicks the mouse looks dead there too, and the answer would be wrong | the guide moves "Open VM Screen" to the first step that needs it |
| HL-18 | Does "Shut Down..." turn Windows off at the desktop, at the sign-in screen and when locked, before and after finalisation? **Partly answered on the PC, 23 December 2026, before finalisation:** at the lock screen Windows ignores the virtual power button; with a guest agent channel in the VM the same call ends it in 12 to 28 seconds (F9.50 of the Phase 4 platform facts). New VMs get that channel (UX-7 in PROGRESS). The desktop and the state after finalisation are open | press it in each case | Force Off; the texts name it earlier |
| HL-19 | Optional, for O-L9: does the client work inside bubblewrap as outlined in section 18: picture, keyboard, mouse, sound, clipboard, GNOME's question? | by hand in a terminal, after HL-5 | the outline is wrong or not worth it; record why |

---

## 16. Owner decisions

**Answered on 2026-12-23**, each time with the proposal: **O-L1** B7; **O-L5** on; **O-L7** the second cable: a
DisplayPort cable from the NVIDIA card to the same monitor, whose HDMI input stays on the mainboard; **O-L9** yes,
under the two rules. The owner answered O-L9 knowing that malware in this Windows could perhaps reach the Fedora
account; this PC is for tests and holds no important files. So L2c does not start before a final B8 exists.

For the others the proposal applies until the owner answers. O-L9 had to be answered before the VM screen is
opened with a real Windows for the first time (sections 2.2, 9 and 15). The list "Butuh keputusan pemilik" in
PROGRESS holds the same answers.

| # | Decision | Proposal (cautious) | The alternative and its price |
|---|---|---|---|
| O-L1 | Which Looking Glass release | **B7**, the stable one, on both sides. It is the only version that upstream calls finished. In the trial its client did everything that this design needs, in 248 recorded runs, and its program for Windows needs no display driver of its own. Its weak point is O-L9. As soon as a final B8 or a repaired B7 exists: change at once (section 20) | **B8-rc1 now.** The strongest argument for it: it checks what Windows sends, B7 does not. After B7 upstream made 35 changes whose message speaks of memory safety [F: 1.15]. It also builds and runs on Fedora 45, needs no plug and no second cable, and copies files over the clipboard. The strongest argument against it: upstream calls it a preview, "Use at your own risk", and its Windows side, a new display driver, is untried here. That driver switches off the other displays of Windows unless one changes a setting; the client crashes at every start when it cannot set up its folder for the clipboard; and there are open faults [F: 1.14] |
| O-L2 | Who provides the client | the owner builds it with the guide: a dozen commands to copy, and in the trial about two minutes of computing | blueVM later ships it as its own package, built in its own CI from the pinned archive. The licence allows it [F: 1.4]. Then blueVM has to follow every release and Fedora version |
| O-L3 | Kernel module kvmfr | **no**; decide after the measurement (HL-11) | possibly smoother. Price: a key of its own in the Secure Boot list of this PC (blue screen at a restart, password), a rebuild at every kernel update, a libvirt setting for all VMs, raw QEMU arguments in the profile |
| O-L4 | Who may see AND change the picture | administrators (the group `wheel`), today only the owner. Every program of theirs can do it without a password | exactly one account: one more line with an ACL, and bluevm-host must learn a user name |
| O-L5 | Open automatically by default | **on**, with a switch per VM | off by default: one more click at each start |
| O-L6 | Keyboard and mouse | both stay in Fedora; Windows gets them through the VM screen | a second keyboard and mouse only for the VM, for direct mode without the console window. Needs its own design with a way back |
| O-L7 | A display on the NVIDIA card | **First a question to the owner: which inputs does the monitor have, and which refresh rate does each one take at 1920x1080?** With a second free input: try the second cable first, buy nothing. Without one: a dummy plug | a dummy plug right away. It must list 1920x1080 at 144 Hz, and not every plug does [F: 7.6]. Without a second input the second way of section 8.3 does not exist |
| O-L9 | **May the client B7 be used with this Windows, although its faults are open?** Malware in this Windows could perhaps also reach the owner's Fedora account [F: 1.15] | **Yes, for v1**, under two rules: nothing in this Windows that the owner does not trust, and a repaired release as soon as one exists. The strongest argument: it takes a Windows that is already taken over, nobody has shown a working attack, and the only version with the repairs is a preview | **No.** The strongest argument: 35 such repairs came after B7 and it has none of them; nine are in the part that talks to QEMU's display server, so a QEMU that was taken over is a second way in. The faults can be read in public, and whoever uses them gets the Fedora account of an administrator. "No" means: do not press "Open VM Screen", do not finalise the VM, remove the client if it is built. Windows stays usable in the console window, without the speed of the NVIDIA card. Other ways: B8-rc1 now (O-L1); first a second wall around the client (section 18), which is untried and incomplete; or wait for the final B8 |
| O-L10 | What happens to the emulated display when the VM is finalised | **it goes**, as Phase 3 designed it. Windows then has one display, and nothing can open on an invisible one. The way back is "Restore Setup Display..." | it stays, as upstream recommends. The VM screen then shows the firmware, a question of BitLocker, blue screens, restarts and a Windows without Looking Glass by itself [F: 7.8]. Price: the owner switches the second display off in Windows once, and Phase 3's finalisation, the rule of section 4.8 and the texts change. It can be tried without new code: leave the step "Finalize..." open; then the VM screen is opened by hand |

There is no O-L8. The new evidence of the trial changes the weight of O-L1 and O-L9 but not the proposals: the
repairs speak for B8, and what is left against it, its untried Windows side, is exactly the part that no
container can try.

---

## 17. Risks and mitigations

| Risk | Mitigation |
|---|---|
| **A Windows that was taken over uses the open faults of B7 to reach the Fedora account** [F: 1.15] | only trusted software in this Windows (guide); the client is built with the usual protections and never runs as root; the owner decides before the first use (O-L9); a repaired release is a reason to change at once. The rest risk is not removed. A second wall is the first item of section 18 |
| Windows fakes the status, writes a false instruction into the log or fills the disk with it [F: 2.16] | start errors count only before the first text from Windows, nothing that Windows writes can make blueVM close the VM screen, quoted lines are cleaned and marked, the log has a size limit (sections 4.6 and 4.7) |
| The plain file is too slow for 144 Hz on the integrated GPU. Upstream warns about exactly this [F: 5.4] | measured before anything else is built for it (HL-11). The rate in Windows can be lowered. O-L3 |
| B7 does not build on the owner's computer or on a later Fedora | it builds in a clean Fedora 45 container (section 8.2); L0 tries it on the owner's computer (HL-1); then O-L1 again. Later, `client-broken` names the cause |
| Upstream calls GNOME unsupported [F: 6.2] | in the trial B7 and B8-rc1 opened their windows on GNOME with a title bar, and GNOME's question about shortcuts worked. Two ways without the client stay (section 8.3); blueVM uses no window option |
| Log texts change in a later release, so messages stop matching. In B8-rc1 nine of 22 did [F: 2.17] | the rules stand in one table per version (L-D21) and are tested with recorded logs of that version. Every other version gets the same honest sentence, never a wrong claim |
| Looking Glass in Windows answers but sends no picture. In the trial 5 of 16 starts, with the program for Linux [F: 2.6] | a status of its own with a next step after ten seconds (section 4.6); HL-5 counts how often Windows does it |
| The owner finalises although Looking Glass does not work yet, because the VM screen shows the emulated display [F: 2.11] | `lg-client` asks for the words in the Setup tab and for a look at the window; the confirmation of "Finalize..." begins with a warning when no picture was seen; "Restore Setup Display..." undoes it |
| A next step or a warning is cut off or hidden in a dialog | blueVM's own dialog shows every text completely (section 7.3); the stand-ins of the tests refuse a text that the owner would not see (section 11.4) |
| Windows hangs, or asks for the BitLocker key, and nobody can see it [F: 7.8] | "Shut Down...", "Force Off..." and "Restore Setup Display..." need no picture; the confirmation of "Finalize..." says it before. O-L10 |
| The VM's display server accepts the client and says nothing, so no window ever opens [F: 2.9] | after 15 seconds blueVM ends the client and says what to do (`spice-silent`), but only when the log ends at the line about the connection. Every other client is left alone |
| systemd or the policy handles the `t` line differently as root or at boot | A Fedora 45 VM did not [F: 4.8]; HL-2 looks at the reference PC. The start gate shows a wrong label before a start |
| Another account, a program or a guide from the web makes the file first, or adds its own tmpfiles line | states `foreign`, `bad-label` and `no-qemu`; the command replaces the file; the refusal `other-tmpfiles-entry` |
| `/usr/local` on a separate disk is mounted too late at boot | the gate says `missing`; running the command again repairs it. Not the case on the reference PC [F: 8.1] |
| The VM starts before the file was prepared | the gate warns at every start, with the command; QEMU's own file gets no picture [F: 4.3]; the VM screen says what to do |
| The console window takes SPICE away and the VM screen closes | the automatic connection of the console is off (section 7.4); no automatic restart of the client; message `connection-lost` |
| A second Looking Glass VM is started with virt-manager's own Run or `virsh`, where no start gate runs | inferred: both write into the same memory, so the pictures mix; no disk is touched. The client says "You have connected SPICE to the wrong guest" in its window [F: 2.11]. When the user then closes that window, blueVM can name a wrong cause, `connection-lost` (section 4.6, rule 5). Shutting one VM down ends it |
| A display on the NVIDIA card makes the firmware use it for the computer's own picture | the integrated GPU stays primary in the BIOS; `start-boot-vga` blocks the start; the cable comes only after VFIO works (HL-16, and the PANDUAN-DUALBOOT note not to connect it earlier) |
| The user passes the only keyboard to the VM | the guard `host-input` refuses it (FASE4 section 7.7) |
| The mouse stops working in the console window during the setup [F: 3.10], and seems dead in the VM screen too | "Open VM Screen" shows the same display and moves the mouse in another way, after OK in both boxes and ScrLk; the status and the guide name these clicks; HL-17 |
| The computer sleeps while the VM runs [F: 6.6] | the guide says to shut Windows down first; HL-15 shows what happens |
| A user follows advice from a forum (SELinux off, Secure Boot off, hiding the VM) | blueVM's messages never point there; the guide names this advice as wrong |
| Many slices touch the closed lists of Phase 4 | only L3 does, after S12, with every list named in section 13.2 |

---

## 18. Later

In the order of their worth today. None of it is needed for the acceptance criterion.

1. **A second wall around the client (O-L9).** Start it inside bubblewrap, a package of Fedora that is
   already on the reference PC [F: 8.1]: without the home folder except a read-only `client.ini`, with only
   the memory file, the GPU, the sockets of Wayland and PipeWire, a read-only `/usr` and a process list of its
   own. This wall has a hole: the SPICE display is a network port, so the client must keep the network. Nobody
   has tried any of it (HL-19). It becomes less urgent with a repaired release, but not useless.
2. **When the measurement is not good enough:** first a lower rate in Windows. Then four instead of five
   cores for the VM, so that Fedora and the client have more [F: 7.11]. blueVM has no function for that in an
   existing VM; it needs a small design of its own, with a way back to the old values. Then kvmfr.
3. **kvmfr (after O-L3).** Then needed: a signed module and its key, a udev rule for the device, the device
   in `cgroup_device_acl` together with /dev/kvm for all VMs [F: 5.3], raw QEMU arguments with one exact
   exception in the test that forbids the `qemu:` namespace, a new profile version, and a new design of
   `display_mode()`, which recognises the mode by the shmem device. blueVM would only detect the module and
   explain; it would not build it.
4. **B8 (O-L1):** section 20, slice L2c.
5. **USB devices in the start gate.** The gate could name every device of the VM that is also the host's
   keyboard or mouse, before the hook refuses it at the start: a keyboard blocks, another input device warns.
   The facts about keyboards come from `qemuhook.host_inventory()` of Phase 4. It lists no mice and no other
   input devices, so that part needs code of its own.
6. **The emulated display stays after finalisation** (O-L10).
7. **Another resolution for an existing VM.** With the VM off, change the size of its shmem device in the XML,
   then restart the computer, because the file keeps its old size until then [F: 4.4].
8. **A client package from blueVM** (O-L2).
9. **Input for direct mode** (O-L6), which also answers O-W5 of Phase 3.
10. **Two Looking Glass VMs at a time:** one name and one tmpfiles line per VM.

---

## 19. What changed, and the answers to the reviews

Two reviews checked version 1, a third one checked version 2. After that the clients B7 and B8-rc1 were built
and run in containers, and version 3 took over the results. A fourth review checked version 3; this is version
3.1. This section has one line for every finding and for every consequence that the trial named.

"Applied" means: the design says now what was asked for. "Applied differently": the goal is met in another
way, and the row says why. "Partly": a part is left out, and the row says which. None is rejected.

### 19.1 What changed, in short

**Version 3.1, after the check of version 3:**

- blueVM ends a client at its start only on proof that the VM's display server is silent. A flood of lines from
  Windows can no longer make it close the VM screen, or say that the VM screen is still starting (section 4.6).
  New: the status `unknown` and the message `start-hangs`.
- A waiter that comes back late no longer changes the console's setting while a newer VM screen runs
  (section 7.3).
- The start gate says "You will see no picture" only when that is true (section 5.1).
- The file lists and dependencies of L4 and L2c are complete (section 12), and section 20 says what B8 changes
  in the start gate, the wizard and the tests of B7.
- Results that a programmer would have had to invent are written down (sections 4.1, 4.2, 4.6, 4.7 and 5.1).

**Version 3, after the check of version 2 and the trial:**

- The client was really run. Everything that the design says about its lines, times and exit codes now rests
  on 248 records of B7. L0 is answered for a container, and L2a no longer waits for the owner.
- The rules about the client's log are data of one version, `CLIENTS` (L-D21). New: the status `no-picture`, a
  time limit for a display server that stays silent, corrected start errors and end rules (section 4.6).
- Confirmations and errors use blueVM's own dialog, which shows every text completely (L-D22, section 7.3).
  What can cost the picture or a frozen desktop stands first (sections 5.1 and 5.3).
- The answer to O-L9 comes before everything else (sections 2.2, 9 and 15), and the guide names every click
  (section 9).
- Real logs of the client are the test data (section 11.6).
- Everything about B8 is in one place, section 20, ready for a slice L2c. The proposal stays B7 (O-L1).
- Section 13.2 follows the finished code of S1, S2, S3 and S6.

### 19.2 The check of version 3: 17 findings

| ID | Severity | Result | Where, and why |
|---|---|---|---|
| C3-1 | major | applied | Section 4.6. `wait_session()` ends a client only when the last line of its log has held the text about the connection for 15 seconds and no part of the log shows that the client left its start; the field `connecting` is new. `session_status()` also asks the first part of the log, and says `unknown` instead of `starting` when the log does not tell. A client that hangs elsewhere in its start gets a next step, `start-hangs`, and is left alone. A flood put into all 96 runs of B7 that can have one ends no client. Tests and mutants: sections 11.1 and 11.5 |
| C3-2 | minor | applied | Sections 3, 11.1 and 12, row L4. Tried with a copy of W5's code and the texts, actions and gate items of L4: 8 of 2,178 tests failed, all of them in the three files that the row names now. The lists of L1 and L3 were tried in the same way and are complete |
| C3-3 | minor | applied | Section 7.3 step 5 and section 7.4; a case of `..._console_setting_table` (section 11.4) |
| C3-4 | minor | applied differently | The text stands in section 20.4, what decides in section 20.5, and section 20.8 names the tests of B7 that change. No constant decides, as was proposed: from L2c on the sentence holds for every VM, because the start gate cannot see which program runs in Windows. B7's sentence had a gap of the same kind and names the last picture too now, which stays in the file (section 5.1) |
| C3-5 | minor | applied | Section 12, row L2c, with L5, L6 and L8. `display-lg-prereq` is a fixed text that L2c writes anew (section 20.4). The same search found that two help texts need a form for a PC without a client (section 20.4), and that a few tests of B7 cannot stay as they are (section 20.8) |
| C3-6 | minor | applied | Section 4.6: (a) the code `unknown`, `picture_seen` False; (b) without a log `starting`, `picture_seen` False; (c) with an empty log the version that the probe found. A fourth case turned up: a log with text but without a version line comes from a program that could not even begin, and gives `client-broken` |
| C3-7 | minor | applied | Section 5.1: the sentence stands only where `open_screen()` refuses the file. The text of the state `foreign` said that the other account "can see" the picture, although the VM screen does not open with such a file; it says "could" now, and that the VM screen does not open |
| C3-8 | nit | applied | Section 5.1 (which row counts first, `owner_name()`) and section 5.3 (`shut_down_confirmation(guest)`). The same gap at two other places: `already_open_question()` and the message `no-running-vm` (section 4.7) |
| C3-9 | nit | applied | Section 4.6, rows 9 and 10; section 20.2, rows 11 and 12; section 10 point 6; [F: 2.16]; a test and a mutant |
| C3-10 | nit | applied | Section 4.2. One example is not taken over: `find_client()` skips a file in a folder that is mounted without the right to run programs, because the system then denies that right, so the message is `no-client` |
| C3-11 | nit | applied | Section 4.6, rule 5, and [F: 2.12] name it as the one exception, and section 17 says when the owner could meet it. The order of the two lines would tell the cases apart, but B8 writes them the other way round, and one Looking Glass VM with an honest Windows never gets there |
| C3-12 | nit | applied | Section 4.6: rules 5 and 6 look in both parts, row 10 means the start part, row 5 the same or a later line, and a text behind `Shutdown` or `Disconnected` does not matter. Section 20.2 the same |
| C3-13 | nit | applied | Section 7.3: a second scrolling box, at most 300 pixels high |
| C3-14 | nit | applied | `message(..., automatic=True)`, handed on by `open_screen()` (sections 4.1, 4.6, 4.7, 7.3 and 7.5) |
| C3-15 | nit | applied | Section 11.3, `reference_host()` |
| C3-16 | nit | applied | Section 20.2, and row B8-7 of section 19.5 |
| C3-17 | nit | applied | Section 8.2 and HL-1; the same for the flags of B8 in section 20.6; [F: 1.7, F: 1.16] |

### 19.3 The check of version 2: seven findings

| ID | Severity | Result | Where, and why |
|---|---|---|---|
| V-1 | major | applied differently | Sections 4.1, 4.7, 5.1, 5.3, 7.3, 7.7 and 11.4, L-D22. The proposal was virt-manager's dialog with its second text, and a question of its own before "Finalize...". Instead all confirmations and errors go through `vmmBlueVMConfirm`, which has no limit of 512 characters; the warning is the first line of the Finalize confirmation. `ScreenError` carries title, text and log lines by name, and the stand-ins refuse a text that the owner would not see |
| V-2 | minor | applied | Section 5.1: each warning shows its advice on the next line, with a test for the order (section 11.1) |
| V-3 | minor | applied | The clicks (OK, OK, ScrLk, Allow, ScrLk) in the status `waiting` (section 4.6), sections 7.6, 8.2 and 9 steps 1 and 9, HL-17, section 17, [F: 2.11, F: 3.10]. The trial showed two details more: the box comes after about one second, not 30, and after Allow ScrLk is needed a second time |
| V-4 | minor | applied | Section 2.2 step 1, the top of section 9, sections 8.2, 15 and 16, each with what "no" means |
| V-5 | minor | applied | Sections 3 and 12: `setupcheck.py`, `test_bluevm_setupcheck.py` and `test_bluevm_hostflow.py` belong to L3, `test_bluevm_ui.py` and `test_bluevm_gtkguard.py` also to L6. Section 11.4 says how the menu test replaces the observer |
| V-6 | nit | applied | `picture_way()` with five ways (section 4.7); every message is tested with each |
| V-7 | nit | applied | `message()` made in L2a, the table of names in section 4.7, the title of the gate item and the return value of `running_looking_glass_vms()` (section 5.1), `user_by_name()` (section 13.2), which XML counts and who reads the SELinux state (section 4.1), `cannot-close`, and "runs" means the process (section 7.3) |

### 19.4 The trial of B7: 22 consequences

| ID | Severity | What the trial asked for | Result | Where, and why |
|---|---|---|---|---|
| B7-1 | major | Look for the text of a password before the text of a refused connection | applied | Section 4.6, start errors 1 to 3 |
| B7-2 | major | Two missing texts for a wrong desktop and a missing graphics driver; "the user closed it" only when a status line exists | applied | Start errors 7 and 8, rule 6 |
| B7-3 | major | A settings file or folder that cannot be read is `bad-config`, with its path | applied | Sections 4.2 and 4.7, start error 10 |
| B7-4 | major | Say that two boxes come, that their OK needs the mouse, that they close by themselves, that the mouse needs ScrLk | applied | Sections 4.6, 7.6, 8.2 and 9, [F: 2.11] |
| B7-5 | major | A status of its own for `Starting session` without a picture | applied | `no-picture` with `NO_PICTURE_LIMIT` (sections 4.6 and 4.7) |
| B7-6 | minor | The other texts with which B7 gives up | applied | `gave_up` in section 4.6 |
| B7-7 | minor | With `spice:enable=no` a window closed while waiting ends with 255 | applied | Rule 6, third condition |
| B7-8 | minor | A time limit for `starting` | applied | `START_LIMIT` and `spice-silent` for a display server that says nothing; for every other client that stays `starting` the text of `start-hangs` after two minutes (sections 4.1, 4.6 and 4.7) |
| B7-9 | minor | With B8 in Windows the status is `guest-not-ready`; its text names the version first | applied | Section 4.7, [F: 1.2] |
| B7-10 | minor | `Format:` does not prove a visible picture; `lg-client` also asks what the window shows | applied | Sections 4.6 and 5.4, HL-5 |
| B7-11 | minor | After Allow ScrLk again; after Deny the Windows key stays with GNOME | applied | Section 9 steps 1 and 9, [F: 6.3] |
| B7-12 | minor | When Looking Glass already runs, its picture comes at once | applied | Sections 7.6 and 9 step 9 |
| B7-13 | minor | `dnf history undo` needs `--ignore-extras` | applied | Section 8.2 |
| B7-14 | minor | Show the line that decided and its ` Error:` line, not only the last 40 | applied | `log_lines` in section 4.7 |
| B7-15 | minor | Test cases from the records | applied | Sections 11.1 and 11.6 |
| B7-16 | nit | Leave out `wayland-protocols-devel` | applied | Section 8.2 |
| B7-17 | nit | The log limit also counts for picture buffers; a full log freezes the status | applied | Section 4.6, "A limited log" and "The limit counts" |
| B7-18 | nit | Decode with `errors="replace"`, look inside lines | applied | Sections 4.2 and 4.6 |
| B7-19 | nit | The log also holds the name and the UUID of the VM | applied | Section 10 point 11 |
| B7-20 | nit | Note `UPS` before the graphs cover it | applied | Section 2.3 step 2 |
| B7-21 | nit | After ScrLk+V the status must not say that the window shows Windows | applied | Section 4.6: "Windows sends its picture to the VM screen" |
| B7-22 | nit | A client of an unknown version that the user closes while it waits ends with 255 | applied | Rule 3 with `QUICK_END` (section 4.6) |

### 19.5 The trial of B8-rc1: 23 consequences

"Today" and "if B8" are the trial's own words: the first ones hold for v1 too.

| ID | Severity, when | What the trial asked for | Result | Where, and why |
|---|---|---|---|---|
| B8-1 | major, today | As B7-3: no option table is not "lacks an option" | applied | Section 4.2 |
| B8-2 | major, today | As B7-2 | applied | Section 4.6, start errors 7 and 8, rule 6; for B8 section 20.2 |
| B8-3 | major, if B8 | The client must not ask Windows for the size of its window | applied | `win:setGuestRes=no` (section 20.3) |
| B8-4 | major, if B8; also a user who installs B8 today | A message of its own for a missing FUSE | applied | `no-fuse` (section 20.4) and the wall with bubblewrap (section 20.5). Today every B8 client gets the message for an unknown version, which names the guide (section 4.7) |
| B8-5 | major, if B8 | Another text for "the server ended it", asked before "the user closed it" | applied | Section 20.2, `server_ended` and rule 5 |
| B8-6 | major, if B8 | A refused connection and a password must end the client | applied | `spice:waitForServer=no` (section 20.3) |
| B8-7 | major, if B8 | Nine of the 22 texts are different | applied differently | Section 20.2. One proposed text is not taken over: `failed: LGMP_...` stood 3,813 times in the log of a client that then showed its picture. The texts with which B8 gives up were read in its source |
| B8-8 | minor, today | As B7-22, seen with B8 | applied | Rule 3 (section 4.6) |
| B8-9 | minor, if B8 | A wrong version that comes later is not in the log, and its box is hidden | applied | `win:disableWaitingMessage=yes` (section 20.3), the text of `guest-not-ready` (section 20.4) |
| B8-10 | minor, if B8 | No sound when the client is built with `usbredir-devel` | applied | The package stays out (section 20.6) and `spice:usbAudio=no` (section 20.3) |
| B8-11 | minor, today | As B7-17; with a small limit the client crashes | applied | Section 4.6, "The limit counts" |
| B8-12 | minor, today | As B7-7 | applied | Rule 6, third condition |
| B8-13 | minor, if B8 | ScrLk+V does not show the emulated display | applied | `shows_both` (sections 20.2 and 20.4) |
| B8-14 | minor, if B8 | The mouse in the emulated display needs ScrLk, at the first time twice | applied | Sections 20.4 and 20.7 point 5 |
| B8-15 | minor, if B8 | Messages for a missing font and for two options that exclude each other | applied | `no-font` (section 20.4). The second text also exists in B7, so it is in section 4.6, start error 9 |
| B8-16 | minor, if B8 | `[spice] clipboard=no` no longer stops both ways | applied | Section 20.7 point 6 |
| B8-17 | minor, today | The owner's choice rests on 35 commits, not six | applied | [F: 1.15], section 10 point 5, O-L1 and O-L9 |
| B8-18 | minor, if B8 | QEMU's own file probably gets pictures, so `unprepared` is more than a warning | applied differently | The source shows that it does get them [F: 4.3]. Section 20.5: the start gate then says that every user can see the picture, but it does not block. Windows has to be installed before anybody can prepare for Looking Glass, and the reference PC has one account |
| B8-19 | nit, today | Four installed files; four warnings of CMake | applied differently | Only in section 20.6. Section 8.2 is about B7, which installs three files and removes them without a warning |
| B8-20 | nit, if B8 | Another package line | applied | Section 20.6, tried as written in the trial |
| B8-21 | nit, today | `-fcf-protection` has no effect | applied | The flag is gone from section 8.2, [F: 1.16] |
| B8-22 | nit, today | Match the message alone, decode with `errors="replace"`, keep "ends with" | applied | Sections 4.2 and 4.6 |
| B8-23 | nit, if B8 | Another order at the start; the box comes after two to three seconds | applied | Sections 20.2 and 20.3, [F: 2.6, F: 2.11] |

### 19.6 Security review of version 1: 11 findings

| ID | Severity | Result | Where, and why |
|---|---|---|---|
| SEC-1 | major | applied | [F: 1.15], section 10 point 5, section 17, the warning at the top of the guide (sections 8.2 and 9), the argument against B7 in L-D1 and O-L1. The second wall is not in v1: a sandbox that nobody has tried would stand in front of every start of the VM screen and fail in new ways. It is the first item of section 18 with its known hole, HL-19 tries it, and the owner accepts or refuses the risk in O-L9 before the first use. The compiler protections are in section 8.2 and were found in the finished program |
| SEC-2 | major | applied | Start errors count only before the first line after which Windows can write (section 4.6, rule 4). No text from Windows stands in a status. Every quoted part is one cleaned line of at most 200 characters, and the lines under "Details" are marked (section 4.7). Section 10 point 6, [F: 2.16], tests with forged logs and the mutant that was asked for |
| SEC-3 | minor | applied | A limit of 64 MiB with `resource.prlimit()`; blueVM reads 64 KiB from each end (section 4.6). With Python's default settings the client is killed at the limit; with `restore_signals=False` only the log stops growing. The trial showed both |
| SEC-4 | minor | applied | `detect_client()` returns `root` before anything is started (section 4.2), with a test and a mutant |
| SEC-5 | minor | applied | `prepared` is a positive list, owner `qemu` only; state `foreign`; `no-qemu` looks at all groups of QEMU's account (sections 4.3 and 5.1). `open_screen()` refuses a foreign file too |
| SEC-6 | minor | partly | The remaining pictures are named in section 10 point 3, in the guide and in [F: 4.3], and section 6.4 names two ways to clear them: a restart, or a rollback followed by the command. The command itself does not offer to empty a prepared file: each time would be one more transaction, and FASE4 section 5.5 refuses to undo the first one while later ones on the same file exist |
| SEC-7 | minor | applied | Only addresses in 127.0.0.0/8 and ports 1 to 65535 (section 4.4). `spice-password` says to keep "Localhost only" (section 4.7). [F: 3.2] |
| SEC-8 | minor | applied | (a) the exact rule in `Runner.authorize()`, with test and mutant; (b) three rows of inputs; (c) the exception is written down, and the plan shows owner, group, mode and label of the file that goes (sections 6.2, 6.3 and 13.2) |
| SEC-9 | minor | applied | A new log file at every launch, made with `O_EXCL` after the old name is removed (section 4.6). Tried with two processes on the reference PC |
| SEC-10 | nit | applied | [F: 4.9], section 6.1. The advice is always the command, never "wait" (section 5.1). The rest risk stands in section 10 point 3 |
| SEC-11 | nit | applied | (a) L-D8, section 10 point 2 and O-L4 name silent write access; (b) section 10 point 4; (c) both warnings are in the guide's list (section 9) |

### 19.7 Feasibility review of version 1: 16 findings

| ID | Severity | Result | Where, and why |
|---|---|---|---|
| FEA-1 | major | applied | [F: 2.6, F: 2.11]. `connected` needs the line of the first picture; the help of `lg-client`, the texts of `waiting`, a title of its own for `guest-not-ready`, a warning before finalising; HL-5 asks for the words in the Setup tab and for a look at the window (sections 4.6, 5.3, 5.4 and 15) |
| FEA-2 | major | applied | The emulated display stays the main one until finalisation takes it away; no step makes the other one the main display (sections 9 and 5.4). ScrLk+V is in [F: 2.15], in the help and in the guide; it worked in the trial |
| FEA-3 | major | applied | L-D20. "Shut Down..." in the Setup tab (sections 5.3 and 7.1), a sentence that fits the state of the VM at the end of every next step that needs a picture (`picture_way()`, section 4.7), a sentence for finalised VMs in the start gate (section 5.1) and before finalising. Keeping the emulated display is O-L10. HL-18 tries the button |
| FEA-4 | major | applied | `bad-config` already from the probe, with the line and the file; only good results are kept (section 4.2) |
| FEA-5 | major | applied | The pass rule compares with what the scene produces, the heavy game is judged by frame times only, the four-core test is not in v1 (sections 2.3 and 18). Whether the mouse stays captured is asked first in HL-12, with a second mouse as the way out |
| FEA-6 | minor | applied | The same change as SEC-9 |
| FEA-7 | minor | applied | `explain_exit()` gets the state and the reason; message `vm-crashed`; two minutes also for `reconnecting`; `stopping` counts as ended (sections 4.6, 4.7 and 7.6) |
| FEA-8 | minor | applied | [F: 3.10], HL-17, and the way out in the first step of section 9, with its clicks (V-3) |
| FEA-9 | minor | applied | The guide and the tooltip say "Keep a blueVM window open"; the tray icon is not promised; the limit for a start without the main window is written down (sections 7.1 and 7.5, DL-6) |
| FEA-10 | minor | applied | Slice L0 with the window test of section 8.2 (sections 12 and 15). It is done in a container, so no code waits for it any more |
| FEA-11 | minor | applied | [F: 6.6], a row in section 7.6, the guide, a risk, and "Save all work first" in HL-15 |
| FEA-12 | nit | applied | Section 18 item 7: only a restart |
| FEA-13 | nit | applied | More simply than proposed: blueVM remembers no earlier value and writes 0 or -1 (section 7.4) |
| FEA-14 | nit | partly | The status names "the key you chose". The privacy sentence is not tied to a step or to finalisation, because it was wrong for a different reason: QEMU's own file never gets a picture with B7 [F: 4.3]. It appears only for a file through which others can really see one (section 5.1) |
| FEA-15 | nit | applied | O-L7 first asks which inputs the monitor has and which rate each takes (also sections 2.2 and 8.3) |
| FEA-16 | nit | applied | v1 knows only B7; no slice L7 and no check result in `bluevm-host check`; L2 is split (L-D1, L-D10, sections 5.2, 12 and 18) |

### 19.8 What the editor found while checking

| Point | Where |
|---|---|
| The documented build of B7 has no optimisation at all, which also spoils the measurement | [F: 1.16], section 8.2 |
| With B7 no picture gets into the file that QEMU makes itself, so not every account can read it | [F: 4.3], sections 5.1, 6.5 and 10 |
| `Starting session` is no proof of a picture, and the line about too little memory stands before the line of the picture it belongs to | [F: 2.6], section 4.6 |
| A client that gives up by itself ends with exit code 0 and the same last line as a closed window | [F: 2.12], rules 6 and 7 of section 4.6 |
| virt-manager has no switch for TLS, so advice to switch it off would lead nowhere | text of `spice-settings` (section 4.7) |
| Undoing a second run would have removed the runtime file that the first run still promises | section 6.4 |
| `systemd-tmpfiles` was missing in the tools that check #15 of Phase 4 looks for | section 13.2 |
| The rules of sections 4.6 and 20.2 were programmed again from this text and run over all records: 248 of B7, 157 starts of B8-rc1. No message differs from what the known cause asks for. In 11 runs of B7 the status is now `no-picture` and no longer `waiting`. The corrections of version 3.1 change no result of any record; only the logs made for the test, with a flood or a false name, come out differently | sections 4.6, 11.6 and 20.2 |
| The one start whose first line that tells a status needed 8.8 seconds had a QEMU that was stopped, so it says nothing about the normal time | [F: 2.6, F: 2.9] |
| B8's Windows part switches off all other displays of Windows by default. blueVM's way back to a picture, the console window, would then stay empty. The trial's report does not mention it, because it had no Windows | section 20.7 point 3 (read) |
| W5's code shows the advice of a warning, but puts the recovery command before the warnings | section 5.1; L4 changes the order |
| Names that differ in the finished code: `Runner.authorize()`, `setupcheck._TOOL_USES`, 17 entries in the allowlist, `open_trusted_dir()`, `txn.container_refusal()`, `hostinspect.selinux_state()`, `rm -f` in `MANUAL_REMOVAL`, the names of the fakes, POTFILES only for modules with texts | sections 4.1, 6.2, 6.3, 6.4, 11.3 and 13.2 |

### 19.9 What nobody has checked

The corrections of version 3.1 were checked once more by an independent checker (2026-12-23): by reading, by
calculation, with the recorded logs, and against main at b883bd920. The small text changes that followed from it
were not checked again. Besides that:

- Nothing was run as root, with a real Windows, with a VM of libvirt or on the owner's desktop. HL-1 is
  answered for a container only; HL-2 to HL-19 are open, among them the label written as root and at boot
  (HL-2; later the same day a Fedora 45 VM has shown it, [F: 4.8]) and whether `hostinspect.holders()` sees
  QEMU (HL-4).
- The trial had no graphics card and no Windows. Its pictures came from Looking Glass's own program for Linux
  and from a test sender, the processor drew them, and SELinux took no part. Which lines the real program for
  Windows causes, and how often it answers without a picture, is not known.
- Whether the open faults of B7 can really be exploited, and which rights a program in Windows needs for that,
  was not assessed. The 35 commits were chosen by their messages; nobody judged each change. The code for
  SPICE, sound and clipboard of both releases was not reviewed for memory safety.
- The Windows part of B8 was only read. Section 20.7 and the rows about the pictures in section 20.5 rest on
  that.
- That the recovery command ends within the first 18 lines of the dialog was computed, not seen on a screen.
- That a QEMU that was taken over can send a false name of the VM was tried only with a log made for the test.
- W5, S4, S5, S7, S9, S12 and the slices after them are not merged. What section 13 says about them can still
  move.
- Whether Fedora's usual firewall zone is active on the reference PC, whether sandboxed programs (Flatpak) can
  reach the SPICE port, and what a soft reboot does to the shared memory file.
- The facts about kvmfr, performance, display plugs, drivers and signatures (sections 5 to 7 of the facts file)
  were not compared with their sources again.
- The behaviour of a real Windows 11: where the taskbar, questions of the administrator and the sign-in appear
  with two displays, the order of its displays, the virtual power button, the events 3076 and 3077, and the
  SPICE agent in the ISO that the owner will download.
- Which inputs the owner's monitor has, and what GNOME and Windows do when its input is switched.

---

## 20. If the owner chooses B8, or when the final B8 is out (slice L2c)

This is the complete list of what blueVM needs for B8. Nothing of it is in v1, and no other section speaks for
B8. It describes **B8-rc1** as it ran in the trial (157 recorded starts on Fedora 45, without Windows). "Read"
marks what was only read in B8-rc1's source or documentation. The facts are [F: 2.17] and the ones named
below.

### 20.1 When it starts, and in which order

L2c starts only when the owner answers O-L1 with B8, or when a final B8 exists. For every other version than
B8-rc1, the final B8 included, these steps come before any code:

1. Build that version in a container with section 20.6.
2. Look for every text of section 20.2 and every option of section 20.3 in its source and in its `--help`.
3. Repeat the runs of section 20.8. Correct sections 20.2 to 20.4, and the facts that section 20.5 names, where
   the new version differs.

Then L2c adds the table `CLIENTS["B8-rc1"]` or `CLIENTS["B8"]` (the key is the text in the brackets of the
client's first line), and sets `KNOWN_VERSION` to it. The table of B7 stays as long as somebody can still have
that client.

**Both sides change together** [F: 1.2]. For a VM that already runs with B7 and is finalised, the guide gives
this order, so that Windows can be seen at every moment (read, not tried):

1. Build and install the client of B8. From here on the VM screen shows nothing of the old Windows program.
2. "Restore Setup Display...", then "Start VM...". The console window shows Windows.
3. Install the Windows part there (section 20.7) and restart Windows.
4. Press "Open VM Screen", do the settings of section 20.7, and go on with the steps `lg-host` and `lg-client`.
5. Finalise the VM again. The plug or the second cable is no longer needed.

### 20.2 The rules of B8-rc1

| Field of `ClientRules` | Value for B8-rc1 |
|---|---|
| `extra_args` | the four options of section 20.3 |
| `connecting` | `Connecting to socket`, as for B7 |
| `status` | the status table below |
| `start_end` | `Guest Information:`, `Expected version:` |
| `start_errors` | the table of start errors below, in that order |
| `server_ended` | `SPICE fallback transport session disconnected`, `SPICE fallback server is unavailable` |
| `gave_up` | `Frame transport failed with status`, `Pointer transport failed with status`, `Transport connection failed with status`, `Transport returned a frame without format metadata`, `Transport returned an invalid frame layout`, `Transport changed the frame layout without changing its version`, `Unsupported frame type`, `Renderer failed to configure format`, `Renderer onFrame returned failure`; as with B7 only in a line with `[E]` and `main.c:`. All are read; none appeared in the trial |
| `closed` | the message `Disconnected`, with a capital D. `DISPLAY channel disconnected` is a normal line in the middle of a session |

Three more fields hold what the texts of section 20.4 need to know. L2c adds them for both versions:

| Field | B7 | B8-rc1 | Meaning |
|---|---|---|---|
| `boxes` | True | False | boxes cover the picture while Looking Glass in Windows is silent |
| `shows_both` | True | False | ScrLk+V switches between the picture and the emulated display |
| `own_display` | False | True | the Windows part brings a display of its own, so no plug and no second cable |

**Status:**

| Line of the log | Code | B7 for comparison |
|---|---|---|
| `Waiting for the source to start...` | `waiting` | other words |
| `Starting session` | `no-picture` | the same |
| `Format:` | `connected` | the same |
| `Format:`, and `Transport buffer too small, screen truncated` came after the `Format:` line before it | `too-small` | other words |
| `Waiting for the host to restart...` | `reconnecting` | the same |
| `Please install matching Looking Glass components` | `mismatch` | other words |

- The first status line came 0.2 to 0.9 seconds after the start, and `Format:` at most 0.1 seconds after
  `Starting session`. So the limits of section 4.1 fit B8 too. (Nine clients on one file were slower: the clients
  5 to 9 had their first status line after 1.2 to 2.5 seconds, and the ninth its picture 4.9 seconds after that.)
- A wrong version in Windows is in the log only when it is the first answer that the client gets. When it
  comes while the client waits, the log stays silent and the status stays `waiting`; only a box in the window
  names it.
- With a SPICE server that accepts the connection and says nothing, B8 opened its window and waited. It reached
  `waiting`, so `spice-silent` did not occur. That run had none of the options of section 20.3; nobody has tried a
  silent server together with them. If B8 then stays at the line about the connection, `START_LIMIT` ends it like
  B7.
- After a session B8 writes neither `Waiting for the source to start...` nor a line about a wrong version
  again (read). The status stays `reconnecting` until the next session.

**Start errors.** The rows are tried in this order, and only in the start part of the log:

| # | Text in the start part | Message | Exit in the trial |
|---|---|---|---|
| 1 | `Server reported link error: 7` | `spice-password` | 255 |
| 2 | `Server reported link error: 5` | `spice-settings`, as for B7 | not tried |
| 3 | `SPICE fallback server is unavailable` | `spice-refused` | 255 |
| 4 | `Invalid path to the shared memory file` | `shm-missing` | 255 |
| 5 | `Failed to open:`, and `Permission denied` in the same or a later line | `shm-denied` | 255 |
| 6 | `Failed to map the shared memory device`, or `LGMP_ERR_INVALID_SIZE` | `shm-empty` | 255 |
| 7 | `EGL render failed to start`, `Unable to initialize EGL`, or `Unable to find a suitable renderer` (the last one read) | `no-renderer` | 255 |
| 8 | `No display servers available`, `Failed to initialize the displayserver backend`, or `XDG_RUNTIME_DIR is required` | `no-display` | 255; the last one -11 |
| 9 | `Failed to initialize clipboard file transfer` | `no-fuse`, new | -11, a crash |
| 10 | `Failed to load UI font:`, or `Failed to initialize UI fonts` (the last one read) | `no-font`, new | 255 |
| 11 | the five texts of row 9 for B7 (section 4.6) | `bad-config` | 255; 2 when the settings folder is a file |
| 12 | no line has the `connecting` text, and the last line that is not empty is `Loading config from: <path>` | `bad-config`, "the client cannot read its settings" | 255 |

- Row 1 stands before row 3, because a password prints both texts. Row 7 stands before row 8, because without
  a graphics driver B8 can print `Unable to initialize EGL` and then
  `Failed to initialize the displayserver backend`. Row 8 stands before row 9: without `XDG_RUNTIME_DIR` the
  missing desktop is the reason, not a missing package.
- Rows 1 and 3 need `spice:waitForServer=no` (section 20.3).
- Rows 11 and 12 look only at the lines before the first one with the `connecting` text, like rows 9 and 10 of B7
  and for the same reason (section 4.6).

**The end.** The seven rules of section 4.6 stay as they are. What differs lies in the data:

- `Disconnected` stands in the log in both cases, when the user closed the window and when the server ended
  the connection. `server_ended` decides, and rule 5 is asked before rule 6. In all 9 runs in which the server
  ended the connection, `SPICE fallback transport session disconnected` followed after `Disconnected`.
- `Shutdown`, `purespice_process` and `failed to process spice messages` never appear in B8.
- The refusal of the SPICE server came within 0.07 seconds after the start, the first text from the other side
  never before 0.26 seconds. So row 3 finds it. `server_ended` holds the same text for the case that the order
  is ever the other way round.
- **`failed: LGMP_...` is no text of a client that gives up.** The ninth of nine clients wrote
  `lgmpClientSubscribe failed: LGMP_ERR_QUEUE_FULL` 3,813 times in 4.9 seconds and then showed the picture.
- Exit codes: 0 in a session, 255 while waiting and at a start error, 2 when the settings folder is a file, -11
  without FUSE.

These rules were programmed from this text and run over the 157 recorded starts of B8-rc1. Every status and
every message is the one that the known cause of the run asks for, and `START_LIMIT` ends none of them. Then the
flood of section 4.6 was put into all 50 starts that have a text of `start_end`: no client is ended, the status
is `waiting` when a line of the status table came before that text (6 starts) and `unknown` otherwise (44
starts), and a window that the user closes gives no message.

### 20.3 The four options

| Option | Default | What happens without it |
|---|---|---|
| `spice:waitForServer=no` | yes | A refused connection or a password never ends the client. It tries again 13 to 17 times a second, its log grows by about 17 MiB an hour, and the status says `waiting`, which is wrong. With the option it ends within 0.4 seconds and names its reason |
| `spice:usbAudio=no` | yes | The sound goes through a virtual USB sound card. The profile has no free USB redirection device for it, so there is no sound at all, and no line says so [F: 3.6]. (A client that was built without `usbredir-devel` uses the sound of SPICE by itself) |
| `win:setGuestRes=no` | yes | The client asks Windows for the size of its own window. In the trial 1920x1080 became 1024x731 0.7 seconds after the first picture. Also, `win:autoResize=yes` in the user's `client.ini` would then end the start with 255 |
| `win:disableWaitingMessage=yes` | no | A box "Transport Source Not Available" covers the emulated display after 1.6 to 3.2 seconds, and a box about a wrong version lies behind it, invisible until the user has closed two boxes |

They stand at the end of the command (section 4.5), each with its value. The last two are the one exception to
"no window option" in L-D4. All four were tried together twice: one run with the emulated display, a session
at 1920x1080, a maximised window and an ending VM, and one start without a SPICE server, which ended after 0.4
seconds.

### 20.4 Messages and texts

New messages of section 4.7. The commands are arguments, as everywhere:

| Code | When | Title | Text |
|---|---|---|---|
| `no-fuse` | start error 9 | The VM screen could not set up its clipboard | Looking Glass %(version)s makes a small folder for copied files, and that failed. Start blueVM inside your normal Fedora desktop, not over SSH. If it is started there, install the missing package: %(fuse_command)s. +W |
| `no-font` | start error 10 | The VM screen found no font | Install one: %(font_command)s. Then open the VM screen again. +W |

`%(fuse_command)s` is `sudo dnf install fuse3`, `%(font_command)s` is
`sudo dnf install dejavu-sans-mono-fonts`. Both packages belong to Fedora. Both codes carry `log_lines`.
Neither text says "try again" alone: without FUSE the client crashes at every start, also when `client.ini`
switches the clipboard off.

Texts that take another form for B8. The field of section 20.2 in brackets decides, never the version:

| Text | Change |
|---|---|
| status `waiting`, with an emulated display (`boxes`) | "The VM screen shows the emulated display until Looking Glass in Windows answers. To use the mouse there, press ScrLk. When GNOME asks, choose Allow and press ScrLk again." |
| status `waiting`, without one (`boxes`) | without the sentence about the boxes. The window is black, not the splash picture |
| status `connected` (`shows_both`) | without the sentence about ScrLk+V: there it stops the picture, and the window keeps the last one |
| `guest-not-ready`, `no-picture`, help of `lg-host` (`own_display`) | instead of the monitor or dummy plug: "the display Looking Glass is switched on in the display settings of Windows" |
| `guest-not-ready` | "exactly this version: another one stays silent" stays, and now it is the only hint, because the log does not name a wrong version that comes later |
| help of `lg-host` | "take version %(version)s for Windows (\"Windows IDD\"). Run the installer as administrator, tick \"IVSHMEM Driver\", keep the other parts as they are, then restart Windows." For a client without `own_display` the text of section 5.4 stays |
| help of `lg-client` (`own_display`, `shows_both`) | "you see the display Looking Glass" instead of "the display of the NVIDIA card", and no sentence about ScrLk+V |

- **Without a client** both help texts take the form of `KNOWN_VERSION`. With a client of an unknown version
  `lg-host` keeps the sentence that section 5.4 has for it, and `lg-client` takes the form of `KNOWN_VERSION`.
  `provisioning.py` cannot look into `CLIENTS`, so L2c puts `KNOWN_OWN_DISPLAY` and `KNOWN_SHOWS_BOTH` beside
  `KNOWN_VERSION` in `lgshm.py`. The test that compares `KNOWN_VERSION` with `CLIENTS` compares these two as well.

Two texts change for every VM, because nothing can decide at their place:

| Text | From L2c on |
|---|---|
| the sentence of the start gate about others (section 5.1) | "Every user of this computer can see the picture of Windows while the VM runs, and the last picture until this computer restarts." Section 20.5 says when it appears. B7's words "while the VM screen is open" would be wrong: the owner would believe that closing the VM screen helps |
| `display-lg-prereq`, a fixed text of `ui/bluevm-wizard.ui` | L2c writes it for the new `KNOWN_VERSION`: "Looking Glass needs: the Looking Glass client on this computer (blueVM does not install it, its guide shows how); the same version in Windows, with its own display switched on; and the shared memory file, which you prepare once: when it is missing, the list \"Before the first start\" shows the command. After setup, Windows shows in the VM screen and no longer in the console window." |

`memory-too-small` stays, although it should hardly appear: B8's Windows part leaves out every resolution that
does not fit into the memory (read).

### 20.5 What changes in the other sections

| Place | Change |
|---|---|
| L-D1, L-D4 | the known version; four options after the three |
| 2.2 step 4, 9 step 3, O-L7, HL-6, HL-16 | no second cable and no plug. The rate comes from the settings of the Windows part (section 20.7) |
| 4.1, 5.1 `others_can_see()` | It is true when others may read the file, or when the file is missing, because QEMU then makes one that everybody can read [F: 4.2]. The condition "and this user can write it" goes: B8's Windows part writes pictures also while no VM screen is open (read, not run) [F: 4.3]. This holds for every VM and whatever client is installed, because the start gate cannot see which program runs in Windows. The sentence is added in the states `missing`, `unprepared` and `foreign`, and can then stand together with "You will see no picture ...". (Computed: the recovery command still ends within 18 lines.) The row stays a WARNING: Windows has to be installed before anybody can need Looking Glass |
| 6.5 third row, 10 point 1, 17 "The VM starts before the file was prepared" | QEMU's own file does get pictures, and every account can read them |
| 4.3, no new state | a file larger than the VM's memory needs no state of its own: a normal session worked with one. (Only a recovery area at the end of the file is not found then) |
| 8.2, 9 | sections 20.6 and 20.7 |
| 10 points 2 and 3, O-L4 | the memory also carries keyboard, mouse and clipboard [F: 4.19]. Every program that may read the file can then read what is typed in Windows. The pictures stand in it also while no VM screen is open [F: 4.3] |
| 10 point 5, 17, O-L9 | B8 checks the size and the layout of what Windows sends [F: 1.15]. The question of O-L9 is then answered for the known faults. The rule "nothing in this Windows that you do not trust" stays |
| 10 point 7 | the clipboard also carries files, over a folder below `$XDG_RUNTIME_DIR` |
| 11.1 `..._argv_never_has` | allows exactly the options of the version's table |
| 15 | HL-1, HL-5, HL-7, HL-8, HL-9, HL-11 and HL-13 again: other client, other driver, other way of keyboard, mouse and clipboard |
| 18 item 1, HL-19 | the wall with bubblewrap has to let the client mount its folder with FUSE. Probably it cannot (inferred), and without the folder B8 crashes |
| facts file | for B8-rc1 nothing, its facts are there. For a final B8 these are read again: release, archive, build and open faults [F: 1.1, F: 1.2, F: 1.5, F: 1.7, F: 1.8, F: 1.11, F: 1.14, F: 1.15]; its whole section 2 with the options, texts and exit codes; sound, clipboard and memory [F: 3.6, F: 3.7, F: 4.3, F: 4.18, F: 4.19]; the Windows part [F: 7.1, F: 7.9] |

### 20.6 Building the client

As section 8.2, with these differences. In the trial `make` needed 2 minutes 55 seconds and gave no warning. One
whole build had exactly this package line. The flags of the trial had one more, `-fcf-protection`, which does
nothing [F: 1.16].

```
sudo dnf install cmake gcc gcc-c++ make pkgconf-pkg-config fontconfig-devel libglvnd-devel \
    spice-protocol nettle-devel gmp-devel libxkbcommon-devel wayland-devel libdecor-devel \
    pipewire-devel libsamplerate-devel fuse3 fuse3-devel dejavu-sans-mono-fonts
echo "8820a77c1a68f823be0c19dbcddb1c3a3e6a08a388925da81703665b7e79f971  looking-glass-B8-rc1.tar.gz" \
    | sha256sum -c
```

- The archive comes from https://looking-glass.io/downloads, block "Release Candidate", link "Source"
  (5,067,103 bytes, fetched on 2026-12-22 [F: 1.5]). A final B8 has another name and another checksum, and
  stands in the block "Stable".
- `nettle-devel` replaces `nettle3.10 nettle3.10-devel`; B8 builds with nettle 4.0 [F: 1.9]. `fuse3` and
  `fuse3-devel` are new. `usbredir-devel` stays out: with it the client expects a virtual USB sound card.
- Folder names, compiler flags, `cmake` options, `make` and `make install` are the same. The last command prints
  `Looking Glass (B8-rc1)`.
- `make install` writes four files instead of three. The fourth,
  `~/.local/bin/.debug/looking-glass-client.debug`, has 33 MB and is not needed to run the client.
  `make uninstall` removes all four and prints four harmless warnings of CMake.
- The window test without a VM works as in section 8.2, with a box "Transport Source Not Available" after two to
  three seconds.

### 20.7 The Windows part, and the guide

This is read in B8-rc1's documentation and source. Except where it says so, nobody here has tried it.

1. On https://looking-glass.io/downloads take "Windows IDD" of the same version as the client [F: 7.1]. Start
   `looking-glass-idd-setup.exe` as administrator. Tick **"IVSHMEM Driver"**. Leave "Indirect Display Driver
   (IDD)" and, if it is offered, "Disable old host app" ticked: two programs for the same memory do not work.
2. Restart Windows if the installer asks for it. Windows then has a display named Looking Glass, and an icon
   "Looking Glass (IDD)" stands in the notification area.
3. **Untick "Make LG the only monitor" at once.** Right-click the icon, "Open configuration", section
   Preferences. The setting is on by default. It switches off every other display of Windows, also the
   emulated one: the console window then shows no Windows, and "Restore Setup Display..." would not help
   either. Unticking does not bring a display back that is already off. Switch it on again in Settings >
   System > Display with "Extend these displays". If the console window is already empty, open the VM screen:
   it shows the display Looking Glass.
4. In the same window choose `<add new>`, enter 1920, 1080 and the exact rate of the monitor (144 on the
   reference PC), press "Update", tick "prefer", then "Save & reload driver" [F: 7.9]. Without this the
   display has 60 Hz.
5. The clicks in the VM screen: with the emulated display ScrLk, at the first time Allow, then ScrLk again
   (seen in the trial). No box has to be closed. With the picture of Looking Glass the mouse works without
   ScrLk.
6. Clipboard: in `client.ini`, section `[clipboard]`, `toLocal=no` stops the way out of Windows and `toVM=no`
   the way in. B7's name `clipboardToLocal` still works, with a warning in the log. `clipboard=no` in
   `[spice]` stops only the way over SPICE (read). The guide warns about files that come out of Windows this
   way.
7. Going back to B7: first remove "Looking Glass (IDD)" under "Installed apps", then install B7's "Windows
   Host".

The installer contains a display driver, a driver for keyboard and mouse, and a helper program. Whether
Windows loads them with Secure Boot and memory integrity on is HL-13 again. The rule stays: when Windows
blocks a driver, stop there.

### 20.8 Tests and test data

L2c repeats the tests `..._recorded_logs`, `..._status_table`, `..._status_flood`, `..._start_error_order`,
`..._start_limit`, `..._start_limit_needs_proof`, `..._explain_exit_table`, `..._forged_log` and
`..._forged_vm_name` of section 11.1 with the table of B8. For the flood it takes `b8-rc1-four-options.txt` (the
client came first) and `b8-rc1-picture-closed.txt`, for the start limit `b8-rc1-waiting-closed.txt` up to the
`connecting` text. It adds: `..._b8_argv` (three options, then exactly the four),
`..._b8_server_ended_beats_closed` (both texts in one log), `..._b8_queue_full_is_no_end`, `..._b8_gave_up`
(each text of `gave_up` in a line made for the test, because no recorded run has one), `..._b8_texts` (each field
of section 20.2 with both values, no client, and one of an unknown version). The mutants stand in section 11.5.

The tests about the rules of B7 pass unchanged. These others change:

- `test_bluevm_lookingglass.py`: the version that now has a table is no example of an unknown one any more
  (`..._other_versions_are_unknown`, `..._opens_unknown_version`), and `..._argv_never_has` allows the options of
  each table.
- `test_bluevm_lgshm.py`, `..._others_can_see`, and `test_bluevm_provisioning.py`, `..._gate_others_can_see`:
  the sentence also for QEMU's own 0644 file and for a missing one, never for the prepared file.
- `KNOWN_VERSION` itself in `test_bluevm_lgshm.py`, `..._constants_match_profile`, and every pinned text that
  names it or that section 20.4 changes: `test_bluevm_provisioning.py`, `test_bluevm_setup_ui.py`,
  `test_bluevm_screen_ui.py`, `test_bluevm_wizard_ui.py`.

The files join those of section 11.6, whole and unchanged. The runs used the user `tester`, a VM called
`vmtest` and a made-up UUID; the only text from the reference PC is the name of its processor. L2c searches
them for private data like L2a.

| File | Record | Exit | Last status | Outcome while the VM runs |
|---|---|---|---|---|
| `b8-rc1-help.txt` | help/01-normal | 255 | | version `B8-rc1`, option table, no error |
| `b8-rc1-help-unreadable.txt` | help/09-ini-unreadable | 255 | | `bad-config` with the path |
| `b8-rc1-help-folder.txt` | help/15-config-lg-is-a-file | 2 | | `bad-config` with the path |
| `b8-rc1-spice-refused.txt` | extras/33-options-for-b8-no-server | 255 | `starting` | `spice-refused` |
| `b8-rc1-spice-password.txt` | spice/12-password-no-waiting | 255 | `starting` | `spice-password` |
| `b8-rc1-shm-missing.txt` | shm/01-missing | 255 | `starting` | `shm-missing` |
| `b8-rc1-shm-denied.txt` | shm/10-mode-000 | 255 | `starting` | `shm-denied` |
| `b8-rc1-shm-empty.txt` | shm/02-empty | 255 | `starting` | `shm-empty` |
| `b8-rc1-shm-tiny.txt` | shm/03-100-bytes | 255 | `starting` | `shm-empty` |
| `b8-rc1-no-runtime-dir.txt` | fuse/01-no-runtime-dir | -11 | `starting` | `no-display`, not `no-fuse` |
| `b8-rc1-no-display.txt` | fuse/12-fuse-no-display | 255 | `starting` | `no-display` |
| `b8-rc1-wrong-display.txt` | extras/08-wrong-wayland-name | 255 | `starting` | `no-display` |
| `b8-rc1-no-fuse.txt` | fuse/11-fuse-refused-by-container | -11 | `starting` | `no-fuse` |
| `b8-rc1-no-renderer.txt` | extras/24-opengl-without-driver | 255 | `starting` | `no-renderer`, although the text of `no-display` is there too |
| `b8-rc1-no-font.txt` | extras/07-no-font-at-all | 255 | `starting` | `no-font` |
| `b8-rc1-two-options.txt` | extras/04-autoResize-yes | 255 | `starting` | `bad-config` |
| `b8-rc1-waiting-closed.txt` | end/03-waiting-window-closed | 255 | `waiting` | rule 6, no message |
| `b8-rc1-waiting-server-ended.txt` | spice/06-qemu-quits | 255 | `waiting` | rule 5, `connection-lost` |
| `b8-rc1-picture-closed.txt` | end/03-session-window-closed | 0 | `connected` | rule 6, no message |
| `b8-rc1-picture-taken-over.txt` | two/01-session-first | 0 | `connected` | rule 5, `connection-lost` |
| `b8-rc1-four-options.txt` | extras/32-options-for-b8 | 255 | `reconnecting`; before it `waiting`, `no-picture`, `connected` | rule 5, `connection-lost` |
| `b8-rc1-too-small.txt` | sender/04-picture-larger-than-memory | 0 | `connected`; before it `too-small` | rule 6, no message |
| `b8-rc1-mismatch.txt` | sender/07-other-kvmfr-version | 0 | `connected`; before it `mismatch` | rule 6, no message |
| `b8-rc1-name-with-line-break.txt` | sender/23-name-with-line-break | 0 | checked by `..._forged_log` | no message, and no forged word anywhere |

### 20.9 What the trial did not show

- The whole Windows part: installing it, its signatures, its rate, real pictures, keyboard, mouse and
  clipboard over the shared memory, files over the clipboard, and the setting "Make LG the only monitor".
- A real graphics card, 144 Hz, latency, the kernel module, HDR.
- QEMU's own file with real pictures, SELinux with a real VM, a display that accepts only encrypted connections.
- A SPICE server that accepts the connection and says nothing, together with the four options.
- The client inside bubblewrap.
- Whether the open faults #1361 (an arrow key sticks), #1363 (old windows stay visible after sleep) and #1364
  (processor load of the driver) appear on the reference PC [F: 1.14].
- Anything about a final B8.
