> **Catatan untuk pembaca (23 Desember 2026).** Ini kumpulan fakta platform (Looking Glass, SPICE, libvirt, QEMU, SELinux, systemd, GNOME, Windows) yang dipakai [rancangan Fase 5](FASE5-LOOKING-GLASS.md), ditulis dalam bahasa Inggris. Sebagian besar dibaca dari sumber primer pada 22 Desember 2026. Perilaku client Looking Glass B7 dan B8-rc1 juga dicoba sungguhan di container Fedora 45, tanpa Windows dan tanpa kartu grafis; sumbernya ditulis "Trial B7" atau "Trial B8". Yang dibaca atau dicoba langsung di PC acuan ditandai "reference PC". Di PC acuan sendiri Looking Glass belum pernah dibangun atau dijalankan. Tingkat keyakinan tiap fakta tertulis di sampingnya.

# Phase 5 platform facts (Looking Glass, shared memory, SPICE, GNOME, Windows guest)

Collected 2026-12-22 and 2026-12-23 from primary sources (looking-glass.io, the Looking Glass, PureSpice and LGMP git
repositories, libvirt, QEMU, spice-server, systemd, Linux, GNOME and Fedora sources, Microsoft Learn), from tests on the
reference PC and from the trial of two Looking Glass clients.

Confidence: **high** = official or primary source (or two independent reliable ones), or seen in a test; **medium** = one
secondary source, or an inference from primary sources; **low** = unverified. "Run" marks what the trial showed. "Derived"
marks a conclusion from source code that nobody observed here.

**What was run on the reference PC** (Fedora 45, as a normal user): package and file queries, queries of the
installed SELinux policy, and tests with scratch files on a scratch tmpfs directory. No VM was started there, no
Looking Glass program was built or run on its system, nothing was done as root, and nothing outside the scratch
directory was changed.

**The trial.** On 2026-12-22 the clients B7 and B8-rc1 were built from the archives of F1.5 in rootless containers of
Fedora 45 and run there: 248 recorded runs of B7 and 180 of B8-rc1, among them 157 real starts. The containers had GNOME
Shell 51.2 without a monitor, drawing by the processor (Mesa 26.3.2, llvmpipe), and QEMU 11.1.3 without hardware
acceleration and without an operating system in the VM, with spice-server 0.16.0. Pictures came from Looking Glass's own
host program for Linux and from small test senders that use upstream's LGMP library and headers. So the trial shows how
the client behaves. It says nothing about Windows and its drivers, a real graphics card, speed, libvirt or SELinux. The
transcripts are not in the repository.

Access notes: src.fedoraproject.org and docs.fedoraproject.org refuse automated readers, so Fedora package
data comes from mdapi.fedoraproject.org, packages.fedoraproject.org and the rpm database of the reference
PC. Pages of looking-glass.io without another date were read on 2026-12-22.

Short names of sources. A path after the short name completes the URL:

| Short name | URL |
|---|---|
| LG-dl | https://looking-glass.io/downloads (read 2026-12-22) |
| LG7-doc, LG8-doc | https://looking-glass.io/docs/B7/ and https://looking-glass.io/docs/B8-rc1/ |
| LG7, LG8 | https://github.com/gnif/LookingGlass/blob/B7/ (2025-03-06) and https://github.com/gnif/LookingGlass/blob/B8-rc1/ (2026-11-06) |
| LG-issue | https://github.com/gnif/LookingGlass/issues/ |
| PS7, PS8 | https://github.com/gnif/PureSpice/blob/5e844a62878c74eda556009b91d6c7f1098cf3d2/ (pinned by B7) and https://github.com/gnif/PureSpice/blob/a077e3f4771cb6c7f209f6df77afaae50999a9ef/ (pinned by B8-rc1) |
| LV | https://gitlab.com/libvirt/libvirt/-/raw/v12.6.0/ |
| QE | https://gitlab.com/qemu-project/qemu/-/raw/v11.1.2/ |
| SPS | https://gitlab.freedesktop.org/spice/spice/-/raw/v0.16.0/server/ |
| SD | https://github.com/systemd/systemd/blob/v262/ |
| KN | https://github.com/torvalds/linux/blob/v7.2/ |
| Trial B7, Trial B8 | trial of B7 and of B8-rc1, December 2026, transcripts not in the repository |
| Reference PC | read or tested there on 2026-12-22 as a normal user |

---------------------------------------------------------------------------------------------------

## 1. Releases, sources and building the client

**F1.1 The stable release is B7; B8 exists only as a release candidate.** (high)
- B7: 2025-03-06, commit 27fe47cb, labelled "Recommended for normal use". `/docs/stable/` leads to the B7
  documentation.
- B8-rc1: 2026-11-06, commit 1b485305, labelled "A preview build for testing before a final release. Use at your own
  risk." On 2026-12-22 there is no rc2 and no final B8: `/artifact/B8-rc2/source` and `/artifact/B8/source` give 404.
- The milestone B8-rc2 has six open entries: the issues #1359 and #1360 (removing the Windows driver fails) and the pull
  requests #1337, #1357, #1358 and #1362.
- GitHub's "latest release" is B8-rc1, so "latest" there is not the stable version.
- Earlier gaps from candidate to stable: B6 two and a half months, B7 one year.
- Sources: LG-dl , https://looking-glass.io/docs/stable/ ,
  https://api.github.com/repos/gnif/LookingGlass/releases/latest , https://github.com/gnif/LookingGlass/issues (read
  2026-12-22)
- Design: B7 is the one version that v1 knows (L-D1). What B8 needs stands in section 20.

**F1.2 B7 and B8 do not work together.** (high; run)
- B8-rc1 release text: "protocol changes that are not compatible with B7. The Looking Glass client, IDD, and
  OBS plugin must use matching versions"; users of the old Host Application should keep the complete B7 set.
- Protocol numbers: B7 KVMFR 20 and LGMP 6; B8-rc1 KVMFR 34 and LGMP 12.
- Run, client of B7 with the real host program of B8-rc1 for Linux: no picture, and no word about a wrong version,
  whichever of the two came first.
- Run, client of B8-rc1 with the real host program of B7: when that was there first, `Incompatible LGMP version`,
  `Expected version: 12`, `Current version : 6`. When it came later, no line at all.
- Sources: https://github.com/gnif/LookingGlass/releases/tag/B8-rc1 (2026-11-06) , LG7 common/include/common/KVMFR.h ,
  https://github.com/gnif/LGProtocol/blob/62b52724b63b6e179b8fb7e0c7c03e9a8b4e1636/include/LGProtocol/KVMFR.h ,
  https://github.com/gnif/LGMP/tree/10e3fef41de71d5ecb4fe34e4a6aa721a86df84d , Trial B7 , Trial B8
- Design: the client and the program in Windows always come from the same release (L-D1); the Setup tab names
  the release to install in Windows, and the text of `guest-not-ready` names it first (section 4.7).

**F1.3 B7 copies a display that Windows already has; B8 brings its own.** (high)
- B7 is the "Host Application". The guest GPU "must have either a physical monitor attached to it, or a cheap
  dummy plug"; Windows "will disable the GPU output if there is nothing attached to it and Looking Glass will
  not be able to function".
- B8-rc1 has the Indirect Display Driver (IDD), which "does not require a physical display or dummy plug: it
  creates a virtual Windows monitor". It must not run together with the old Host Application.
- Sources: LG7-doc requirements/ , LG8 doc/requirements.rst , LG8-doc legacy_host/ , LG8 doc/install_idd.rst
- Design: L-D1; the owner needs a plug or a second monitor cable with B7 (O-L1, O-L7).

**F1.4 There is no Fedora package and no official Linux binary of the client.** (high)
- packages.fedoraproject.org and mdapi know neither `looking-glass-client` nor a similar name for Fedora 44,
  45 and Rawhide. A search in Fedora 45's repositories during the trial found none either.
- Upstream: "There are no Linux distribution packages for the client during the development phase"; the client
  is "currently distributed as source code". The download page has source archives and Windows installers only.
- Prebuilt Fedora packages exist only in personal third-party repositories.
- The client is free software under the GNU GPL, version 2 or later.
- Sources: https://packages.fedoraproject.org/search?query=looking-glass ,
  https://mdapi.fedoraproject.org/f45/pkg/looking-glass-client , LG8-doc install_client/ , LG8-doc build/ , LG-dl , LG7
  LICENSE , LG7 client/src/main.c (header) , Trial B7
- Design: blueVM cannot name a package. It detects the client and explains how the owner builds it (L-D2). A
  package made by blueVM would be allowed (O-L2).

**F1.5 The official source archives and their checksums.** (high)
- `https://looking-glass.io/artifact/B7/source` gives looking-glass-B7.tar.gz, 3,214,844 bytes, SHA-256
  `09e506660ccc1b9691d06caa70179b52ffb4393299895cff3c2f0e74fcd69985`, SHA-512
  `a3f0193451c64dbd9ead01538fa53cc78b42d318d54b2eef026fb730811e055bb140b67dcd91c1da5ef09ec74fbb141c791b53264a56a943308b81a6e49e1e93`.
- `https://looking-glass.io/artifact/B8-rc1/source` gives looking-glass-B8-rc1.tar.gz, 5,067,103 bytes, SHA-256
  `8820a77c1a68f823be0c19dbcddb1c3a3e6a08a388925da81703665b7e79f971`, SHA-512
  `167f95188763c078d218c6d8a79d2172594b8e3b8f64e433f9370d4e78861ae1018e9fcd5b9b9a4409f8f4099c7f671f7699d7b3766b9b7883ca6e0981a00749`.
- All hashes were computed from downloads on 2026-12-22; the trial fetched both archives again, with the same result.
  The B7 file also matches the SHA-512 that the Arch package recorded independently, and both archives equal their git
  tags except for dotfiles, test folders and an added VERSION file.
- The archives contain the submodules. GitHub's automatic tag archives do not, so they cannot be built.
- Sources: the two URLs above , https://aur.archlinux.org/cgit/aur.git/tree/PKGBUILD?h=looking-glass (read 2026-12-22) ,
  Trial B7 , Trial B8
- Design: the guide names the official archive and the recorded SHA-256 (sections 8.2 and 20.6).

**F1.6 Upstream signs neither the source archives nor the tags, and has replaced an archive before.** (no signature
high; replaced medium)
- No checksum list, no signature file, unsigned git tags.
- The Arch package history records changed checksums under an unchanged version on 2022-07-04 and 2023-01-10.
- Sources: LG-dl , https://aur.archlinux.org/cgit/aur.git/log/?h=looking-glass (read 2026-12-22)
- Design: a SHA-256 mismatch means "stop and ask", not automatically "attack" (section 8.2, section 10).

**F1.7 Building and installing for one user needs no root.** (high; run)
- Documented steps: `mkdir client/build`, `cd client/build`, `cmake ../`, `make`; for one user
  `cmake -DCMAKE_INSTALL_PREFIX="$HOME/.local" ..` and `make install`.
- Run, B7 with the commands of section 8.2 and two things more, the package `wayland-protocols-devel` (F1.8) and the flag
  `-fcf-protection` (F1.16), which both do nothing: `cmake` 3.6 seconds, `make` 47 seconds without a warning, `make
  install` 1.2 seconds. It writes exactly three files: `bin/looking-glass-client` (2,012,328 bytes),
  `share/applications/looking-glass-client.desktop` and `share/icons/hicolor/scalable/apps/looking-glass.svg`. `make
  uninstall` removes exactly these.
- Run, B8-rc1 with the packages of section 20.6 and the same flags: `make` 2 minutes 55 seconds without a warning. It
  writes a fourth file, `bin/.debug/looking-glass-client.debug`, 33 MB of data for debugging. `make uninstall` removes all
  four and prints four warnings of CMake that mean nothing.
- Sources: LG7-doc install_client/ , LG8-doc install_client/ , LG7 client/CMakeLists.txt , Trial B7 , Trial B8
- Design: the guide installs into `~/.local`; detection looks there first (L-D3); removing the client (sections 8.2 and
  20.6).

**F1.8 All build packages are in Fedora 45's own repositories.** (high; run)
- For a Wayland and PipeWire build of B7 without X11, PulseAudio and backtrace: cmake 4.3.0, gcc and gcc-c++
  16.2.1, make, pkgconf-pkg-config, fontconfig-devel, libglvnd-devel, spice-protocol 0.14.5, gmp-devel, a nettle
  development package (F1.9, F1.10), libxkbcommon-devel, wayland-devel 1.26.0, libdecor-devel 0.2.5, pipewire-devel,
  libsamplerate-devel. The font dejavu-sans-mono-fonts is only the preferred one (F2.10).
- `wayland-protocols-devel` is not needed: both versions use the copy in their own archive (run without the package).
- Run: `dnf` installed 363 packages in a bare container. On the reference PC about 62 would be new (by comparing names).
- Run on 23 December 2026, with exactly the package list and the commands of section 8.2 of the design, in a new
  container without a network during the build: 22 seconds, no warning. **The finished program needs no new package on
  the reference PC:** `ldd -r` finds every library and symbol there, although some packages are older than in the
  container (glibc 2.44-1 instead of 2.44-3, pipewire-libs 1.6.9 instead of 1.6.12), and `--help` names `Looking Glass
  (B7)`. nettle3.10, libdecor, libsamplerate and pipewire-libs are part of that Fedora Workstation installation. So the
  client can be built in a container and copied into `~/.local`; `CMAKE_INSTALL_PREFIX` must name the final folder.
- B8 takes `nettle-devel` 4.0 and also needs `fuse3-devel`, and `fuse3` to run. `usbredir-devel` is only for sound over
  USB (F3.6).
- **Taking the packages back:** `dnf history undo <number>` restores the exact list right after the installation. After
  later updates of only two of the packages it fails with exit 1 and `Failed to resolve the transaction`, and removes
  nothing. With `--ignore-extras` it works and leaves two small packages behind. (Run.)
- The CMake files of B7 and of its bundled libraries ask for CMake 3.10 or 3.15 at least, which CMake 4 accepts.
- Sources: https://mdapi.fedoraproject.org/f45/ (one query per package, 2026-12-22) ,
  https://looking-glass.io/wiki/Installation_on_other_distributions (edited 2026-12-19) , LG7 client/CMakeLists.txt ,
  https://github.com/gnif/LGMP/blob/de89c63bfe5e31f4ff83ea999c17022e235d96e4/lgmp/CMakeLists.txt , PS7 CMakeLists.txt ,
  https://github.com/cimgui/cimgui/blob/d6b4ecda718352bb4adcd30ec25784fd16538b73/CMakeLists.txt , Trial B7 , Trial B8
- Design: the guide's `dnf install` lines (sections 8.2 and 20.6) and its line for taking the packages back.

**F1.9 B7 does not compile with Fedora 45's nettle 4.0.** (high; run)
- nettle 4.0 removed the length argument of the `*_digest()` functions. The PureSpice bundled with B7 calls
  `sha1_digest(&ctx, SHA1_HASH_LEN, hash)` (src/rsa.c:65). It was fixed upstream on 2026-05-11, after B7. B8-rc1 compiles
  with nettle 4.0 (run).
- Run: with `nettle-devel` 4.0 the build of B7 stops at this line with `error: passing argument 2 of
  'nettle_sha1_digest' makes pointer from integer without a cast`.
- Two packagers carry a patch for exactly this line.
- Sources: PS7 src/rsa.c , PS8 src/rsa.c , https://git.lysator.liu.se/nettle/nettle/-/raw/master/NEWS ,
  https://aur.archlinux.org/cgit/aur.git/tree/nettle4-compat.patch?h=looking-glass , Trial B7 , Trial B8
- Design: the guide must not simply list `nettle-devel` for B7 (L-D2).

**F1.10 Fedora 45 also ships nettle 3.10 with its development files, and B7 builds with it.** (high; run)
- `nettle3.10-devel` 3.10.1-7.fc45 and `nettle3.10`. The pkg-config names `nettle` and `hogweed`, which B7's
  build asks for, are the same. The package conflicts with `nettle-devel`, so only one of them can be installed.
- Run: the unmodified B7 archive builds with it. The finished client needs `nettle3.10` at run time; without it the start
  ends with exit code 127 and `error while loading shared libraries: libhogweed.so.6`.
- Sources: https://mdapi.fedoraproject.org/f45/pkg/nettle3.10-devel (2026-12-22) ,
  https://src.fedoraproject.org/rpms/nettle3.10/raw/f45/f/nettle3.10.spec ,
  https://git.lysator.liu.se/nettle/nettle/-/raw/nettle_3.10.1_release_20241230/sha1.h , PS7 CMakeLists.txt , Trial B7
- Design: the guide uses this package instead of a source patch (L-D2). HL-1 repeats it on the owner's computer.

**F1.11 Both versions build on Fedora 45 with its own compiler.** (high; run)
- B7, unmodified, with gcc 16.2.1-3, cmake 4.3.0-7 and the packages of F1.8 and F1.10: exit 0, no warning, with the
  flags of F1.16 and without them.
- B8-rc1, unmodified, with the same compiler and nettle 4.0: exit 0, no warning, with the flags and without them.
- Public builds by packagers fit this: B7 on Fedora 44 (gcc 16.0.1, nettle 3.10.1, 2026-08-05) and B8-rc1 on Fedora 45
  (2026-12-12). They come from third-party package repositories and are read here only as evidence. They must not be
  enabled or advised.
- Sources: Trial B7 , Trial B8 , https://copr.fedorainfracloud.org/api_3/build-chroot/list?build_id=10822118 ,
  https://download.copr.fedorainfracloud.org/results/raro28/wdm/fedora-45-x86_64/11479826-looking-glass-client/builder-live.log.gz
- Design: the build commands of sections 8.2 and 20.6; what is left for the owner's computer is HL-1.

**F1.12 Two build switches matter on GNOME.** (high; run)
- `ENABLE_LIBDECOR` turns itself on only when `libdecor-0` is found; otherwise it is silently off (F6.1). With
  `-DENABLE_LIBDECOR=ON` and without the package `cmake` stops (run with B8-rc1).
- The build uses `-march=native`, so the program must not be copied to a PC with another CPU.
- What the documented commands leave out, optimisation and compiler protections, is F1.16.
- Sources: LG7 client/displayservers/Wayland/desktops/CMakeLists.txt , LG7 cmake/OptimizeForNative.cmake , Trial B8
- Design: the guide sets `-DENABLE_LIBDECOR=ON`, so a missing package stops the build instead (section 8.2).

**F1.13 What a build says about its version.** (high; the two releases run)
- A build from an official archive says exactly `B7` or `B8-rc1` (from the VERSION file). A build from git says
  for example `B7-895-432f4a0c`, with `+` after local changes, or `UNKNOWN`.
- `B7-...` is a development build made AFTER B7. It is not B7 and usually speaks another protocol.
- Sources: LG7 version.cmake , LG-dl (the names of the development builds) , Trial B7 , Trial B8
- Design: only the exact strings are a known release (section 4.2).

**F1.14 Known open problems of B8-rc1.** (#1353 high, run; the others medium: user reports, not confirmed upstream)
- #1353 (2026-11-15): the clipboard folder cannot be mounted. Run: the client then crashes at every start (F2.10).
- #1354 (2026-11-15): `No display servers available` when `WAYLAND_DISPLAY` is not set, see F2.10.
- #1361 (2026-11-30): an arrow key sticks in the guest after changing to the client's workspace with the keyboard.
- #1363 (2026-12-11; Fedora 45, GNOME 51.1, Windows 11 build 26300, plain /dev/shm): after host suspend or a
  long display-off, closed windows stay visible until the resolution changes.
- #1364 (2026-12-14): the display driver uses 35 to 43 % of one virtual CPU while idle.
- Sources: LG-issue 1353 , LG-issue 1354 , LG-issue 1361 , LG-issue 1363 , LG-issue 1364 (read 2026-12-22) , Trial B8
- Design: v1 does not support B8-rc1; it only starts it as a client of unknown version (L-D1, O-L1).

**F1.15 B7's client does not check what Windows writes into the shared memory, and no repaired B7 exists.** (the
faults and the repairs high, read in the source; whether they can be exploited not assessed)
- Damage areas: the client passes the rectangles and their number from the shared memory on without a check. With
  the plain file it copies the picture with the CPU, and that copy limits only the vertical values. A rectangle far to
  the right makes it write behind its buffer, with a distance and with bytes that Windows chooses.
- Pointer shape: the buffer has `height * stride` bytes, but the loops write `width * 4` bytes per row, and arrays with
  sizes from Windows lie on the stack.
- The library LGMP loops up to the number of queues that Windows names, although it has room for 5, and adds offsets
  from Windows without a limit.
- The shared memory is a device of the VM. Whether an ordinary program in Windows can open it, or only one with
  administrator rights, was not found out: the driver's package sets no access rule of its own.
- Repairs of exactly these places, all after B7 (2025-03-06): Looking Glass 09acb0153b63 (2026-07-22), 50b1c9b2e20f,
  ef8636cbebd1 and 556e77192696 (2026-08-24); LGMP 240a284892b6 and c7956eaebd60 (2026-08-24). B8-rc1 (2026-11-06)
  contains the checks.
- **Together 35 commits between B7 and B8-rc1 have a message about memory safety.** They were chosen by their messages;
  nobody judged each change.
  - Looking Glass, 22 of 896: 09acb015, 50b1c9b2, ef8636cb, 556e7719, 8336a271, 56ea0cfa, 957e4ee5, 039a759f, 357d5fd3,
    197b4d06, 5c7431df, b7a1637c, e4658b42, 9c24acc6, 99b4c1c3, 8828e640, ada355e4, bd5d07fa, 9cbf2469, f07dd827,
    eec9aa3a, f15d72cd.
  - LGMP, 4 of 45: 240a284, c7956ea, caa5adf, 51f1639.
  - PureSpice, 9 of 40, the part that reads what QEMU's SPICE server sends: 0794793, 26353e1, 2a6190a, 6abf375, c9324e7,
    2ddc191, 78253c2, b03817f, 0643788. Among them a heap overflow of the clipboard, a use after free and a double free.
- The branch Release/B7 still points at the release commit 27fe47cb, and no security advisory is published (GitHub, read
  2026-12-22).
- The faults were read in the source and recomputed with a small model by a reviewer; nobody triggered them in the real
  program.
- Sources: LG7 client/src/main.c (lines 432, 433, 476-481, 793-795) , LG7 client/renderers/EGL/texture_framebuffer.c ,
  LG7 client/renderers/EGL/cursor.c (lines 209, 264-277) , LG7 common/src/rects.c (lines 100-111, 308-313) ,
  https://github.com/gnif/LGMP/blob/de89c63bfe5e31f4ff83ea999c17022e235d96e4/lgmp/src/client.c (lines 164, 287, 385) ,
  https://github.com/gnif/LookingGlass/commit/09acb0153b63 , https://github.com/gnif/LookingGlass/commit/50b1c9b2e20f ,
  https://github.com/gnif/LookingGlass/commit/ef8636cbebd1 , https://github.com/gnif/LookingGlass/commit/556e77192696 ,
  https://github.com/gnif/LGMP/commit/240a284892b6 , https://github.com/gnif/LGMP/commit/c7956eaebd60 ,
  https://github.com/gnif/PureSpice/commits (from the commit pinned by B7 to the one pinned by B8-rc1) ,
  https://github.com/gnif/LookingGlass/security/advisories (empty) ,
  https://github.com/virtio-win/kvm-guest-drivers-windows/tree/master/ivshmem
- Design: the strongest argument against B7 (O-L1); a risk the owner has to accept or refuse (O-L9); security model,
  point 5 (section 10); a second wall around the client (section 18).

**F1.16 Built with the documented commands, the client has no optimisation and no compiler protections.** (high; run)
- The CMake files of the client and of its bundled libraries name neither a build type nor an optimisation level, so
  gcc uses its default, `-O0`. Only the files of the Windows program set `-O3`. Upstream's steps name no build type.
- They use `-Wall -Wextra -Werror -Wfatal-errors`: any warning ends the build.
- CMake takes `CFLAGS`, `CXXFLAGS` and `LDFLAGS` from the environment the first time it runs in a folder.
- Fedora's gcc does not make position-independent programs by default; Fedora's own packages get that and the other
  protections from flags that a build by hand does not have. `_FORTIFY_SOURCE` needs optimisation; without it glibc
  prints a warning, which is an error here.
- Run, B7: with the flags of section 8.2 and `-fcf-protection` the program is position-independent, binds its functions at
  the start (full RELRO), has a stack protector and 10 fortified functions, and builds without a warning. Without any
  flags it has none of these. B8-rc1 behaves in the same way. (No run had exactly the flags of section 8.2.)
- **`-fcf-protection` has no effect.** The finished program lacks the mark that switches this protection on, because the
  build packs pictures and shaders with `ld -r -b binary` into object files without it: 20 in B7, 25 of 186 in B8-rc1.
- Sources: LG7 client/CMakeLists.txt (lines 51-66) , LG7 host/CMakeLists.txt (lines 18, 19) ,
  https://cmake.org/cmake/help/latest/envvar/CFLAGS.html , https://gcc.gnu.org/onlinedocs/gcc/Optimize-Options.html ,
  https://src.fedoraproject.org/rpms/gcc/raw/f45/f/gcc.spec (16.2.1-3, no `--enable-default-pie`) ,
  https://src.fedoraproject.org/rpms/redhat-rpm-config/raw/f45/f/redhat-hardened-ld (read 2026-12-22) , Trial B7 , Trial
  B8
- Design: the guide sets the flags before `cmake`, without `-fcf-protection` (section 8.2). A slow client would also spoil
  the measurement (HL-11).

---------------------------------------------------------------------------------------------------

## 2. The client's command line, log and end

**F2.1 `--help` is the only way to ask for the version without opening a window.** (high; run)
- The first line on stderr ends with `Looking Glass (B7)` or `Looking Glass (B8-rc1)`, after the normal prefix of a log
  line (F2.6). It is printed before any configuration file is read. Later the table of all options of that build
  follows, headed "The following is a complete list of options accepted by this application", with rows of the form
  `| module:name | -f | value | description |`. The table also holds the window title `Looking Glass (client)`, in the
  middle of a line.
- The program then ends with exit code 255, before it touches the display, the shared memory or SPICE. Run: 0.03 to 0.05
  seconds, everything on stderr, nothing on stdout.
- Three cases end after the version line, WITHOUT the table (run, both versions):
  - a configuration file with a syntax error (F2.4): 255;
  - a configuration file that this user cannot read, also the one in `/etc`: the last line is `Loading config from: PATH`,
    without any error, 255;
  - `~/.config/looking-glass` is a file: `Expected to be a directory: PATH`, exit code 2.
- A wrong VALUE in a configuration file does not show here, only at a real start. An option name without a value makes the
  client print bytes that are no valid UTF-8.
- Started as root it says `Do not run looking glass as root!` and ends before the version line, with 255.
- `--version` does not exist. It logs `Ignored invalid argument: --version` and STARTS the client.
- Side effects of `--help`: the folders `$XDG_CONFIG_HOME/looking-glass` and `$XDG_DATA_HOME/looking-glass` are
  created (mode 0700). When that is not possible: `Failed to create directory: PATH`, and the table still comes.
- Sources: LG7 client/src/main.c (lines 1846-1858) , LG8 client/src/main.c (line 4303) , LG7 common/src/option.c
  (option_print, line 686) , LG8 common/src/option.c , LG7 client/src/config.c (lines 567-645) ,
  LG7 common/src/platform/linux/paths.c , Trial B7 , Trial B8
- Design: L-D3; the rows of the probe (section 4.2).

**F2.2 Option syntax.** (high; run)
- `section:name=value`. Short options have exactly two characters and take the value as the next argument.
- A boolean without a value TOGGLES the current value.
- Unknown options only warn (`Ignored unknown argument: %s`, `Ignored invalid argument: %s`) and the start goes
  on. An invalid value prints `Invalid value provided to the option: X:Y` and ` Error: ...` and ends with 255.
- An invalid value is noticed only for options that check it. Tried: `win:size`, `input:escapeKey`, `app:renderer` and the
  memory file. Other wrong values are taken without a word.
- After a wrong key name for `input:escapeKey` 128 lines with all valid names follow, so the reason is not among the last
  lines of the log.
- Sources: LG7 common/src/option.c , LG8 common/src/option.c , Trial B7 , Trial B8
- Design: every option of the command carries a value, and the probe checks that the build knows all three (L-D4,
  section 4.2); the lines that an error message shows (section 4.7).

**F2.3 The short options for memory and SPICE are the same in B7 and B8.** (high; run)
- `-f` shared memory file (long name `app:shmFile` in B7, `lgmp:shmDevice` in B8); default `/dev/kvmfr0` if it
  exists, else `/dev/shm/looking-glass`. `-c` SPICE address, default 127.0.0.1. `-p` SPICE port, default 5900;
  0 means that `-c` is a unix socket.
- B7 has 100 options, B8-rc1 has 125. Eleven were renamed; the old names still work with a warning in the log.
- Only B8 has `spice:usbAudio` (default yes), `spice:waitForServer` (yes), `win:setGuestRes` (yes) and
  `win:disableWaitingMessage` (no).
- Sources: LG7 common/src/platform/linux/ivshmem.c , LG7 client/src/config.c , LG8 client/transports/LGMP/lgmp.c ,
  LG8 client/transports/SPICE/spice.c , LG8 client/src/config.c , Trial B7 , Trial B8
- Design: the launch command (L-D4); the four options for B8 (section 20.3).

**F2.4 Configuration files are always read, and a file given with `-C` overrides the command line.** (high; run, except
`-C`)
- Order, later wins: `/etc/looking-glass-client.ini`, `~/.looking-glass-client.ini`,
  `$XDG_CONFIG_HOME/looking-glass/client.ini`, the command line, the file named with `-C`.
- A syntax error in any of them ends the start with 255. Before each file the client logs `Loading config from: PATH`,
  then `Syntax error on line N, ...` with one of: `module not specified for option` (a line without its `[section]`),
  `expected new line`, `failed to parse the module`, `expected option name`.
- A comment begins with `;`. A line that begins with `#` is a syntax error.
- After reading the files two more checks can end the start with 255: options that exclude each other
  (`... can't be used simultaneously`, run with B8-rc1, read for B7) and a wrong file for `-C`
  (`app:configFile set to invalid file: ...`, read).
- Sources: LG7 client/src/config.c (lines 567-687) , LG7 common/src/option.c (lines 481, 537, 548, 602, 647) ,
  LG8 client/src/config.c (lines 625-642, 729-734) , Trial B7 , Trial B8
- Design: never use `-C`; the user's own settings keep working; `bad-config` already from the probe (sections 4.2
  and 4.7).

**F2.5 Two window options are traps.** (B8 high, run; B7 read in the source, not met in the trial)
- `win:autoResize=yes` ends B8 at the start with 255, because it excludes `win:setGuestRes`, which is on by default (run).
  `win:fullScreen=yes` works there (run).
- For B7 upstream repaired two faults on GNOME after the release: a possible crash with `win:autoResize=yes`, and
  `win:fullScreen=yes` at the start losing the first size with libdecor. In the trial neither appeared (three runs with
  `autoResize`, two with `fullScreen`, GNOME Shell 51.2).
- Sources: LG8 client/src/config.c (lines 729-734) , https://github.com/gnif/LookingGlass/commit/c66a974f ,
  https://github.com/gnif/LookingGlass/commit/b397b7c6 , Trial B7 , Trial B8
- Design: blueVM sets no window option for B7 (L-D4). The user presses ScrLk+F or maximises the window.

**F2.6 Start order and log lines.** (high; run)
- B7: a display server is looked for by name, then memory file, sound, SPICE (a refused connection ends the start here),
  then the desktop, the graphics driver, the window, and waiting for the guest. So a start that fails at the desktop or
  at the graphics driver has a SPICE connection behind it and ends with `Disconnected`.
- B8: settings, sound, the clipboard folder, font, check for a display, memory file, graphics, desktop with SPICE beside
  it, window, waiting.
- Every log line goes to stderr as `HH:MM:SS.mmm [I] file.c:LINE | function | message`, with the levels
  `[I] [W] [E] [T] [F] [!]`, without colours when stderr is not a terminal. Option errors have no such prefix, and
  libraries write lines of their own form. The words of two threads can run into one line (run: 2 of 248 records of B7,
  17 of 157 starts of B8-rc1).
- Progress lines of B7: `Guest Information:` with `Version  : ...`; `Starting session` = the Looking Glass program in
  Windows answers; `Format: ... 1920x1080 ...` = the description of the first picture arrived. After a Windows restart
  all three come again. `Waiting for the host to restart...` = the guest went away and the client waits; it came about
  one second after the program stopped.
- Times in the trial: the first line that tells a status (one of these or the waiting line, F2.11) 0.16 to 1.01 seconds
  after the start (208 starts of B7, half of them within about 0.4 seconds; one more needed 8.8 seconds, because QEMU was
  stopped then); from `Starting session` to `Format:` at most 0.31 seconds (95 sessions of B7).
- When Looking Glass already runs, the waiting line is missing: `Guest Information:` or `Expected KVMFR version` comes
  first, and the first line that tells a status 4 to 12 lines behind it (18 runs of B7).
- **`Starting session` alone is no proof of a picture.** When the client of B7 was already waiting, B7's own host
  program for Linux answered and sent no picture in 5 of 16 starts. Closing and opening the client again helped 2 of 2
  times. The cause lies in the common part of the program (`host/src/app.c`) and concerns ways to copy the screen that
  have a thread of their own: XCB on Linux and DXGI on Windows, not D12, the first choice on Windows (read; nobody tried
  it on Windows).
- **`Format:` proves only the description of a picture.** With a program that sent one line of each picture the log had
  `Format:`, and the window stayed black.
- When the shared memory is too small, `IVSHMEM too small, screen truncated` comes right BEFORE the `Format:` line of
  the same picture.
- Sources: LG7 client/src/main.c (lines 84, 649, 709, 1139, 1589, 1590, 1733, 1751) , LG8 client/src/main.c ,
  LG7 common/src/debug.c , LG7 common/src/platform/linux/debug.c , LG7 host/src/app.c , Trial B7 , Trial B8
- Design: the log file is blueVM's only evidence (L-D15), with the limits of F2.16; the status line, the state
  `no-picture` and the time limits (section 4.6).

**F2.7 The exit code says almost nothing.** (high; run)
- 255: every start error, `--help`, and every end while the client waits for the guest. 0: only an end during an
  active session. So a normal Windows shutdown usually gives 255, and a client whose SPICE connection was taken
  by another program gives 0.
- Others in the trial: 1 when the desktop ends; 2 when the settings folder is a file; the negative number of a signal:
  -15 after two SIGTERM, -9, -1 (SIGHUP, B8-rc1), -7 when the memory file is cut to 0 bytes while the client runs
  (B8-rc1), -25 at a size limit for the log (F2.16); -6 for B7 without any font.
- Crashes, -11: B7 at its very end in 2 of 10 runs in which QEMU was killed while the captured mouse moved; B8-rc1 at
  every start without FUSE (F2.10).
- Sources: LG7 client/src/main.c (lg_run, main) , LG8 client/src/main.c , Trial B7 , Trial B8
- Design: messages come from the log and the VM state, never from the exit code alone (L-D15).

**F2.8 Shared memory errors at the start.** (high; run)
- No file, or a link to nothing: B7 ` Error: Invalid path to the ivshmem file specified`, B8 ` Error: Invalid path to the
  shared memory file`, both after `Invalid value provided to the option: ...`. The client never waits for the file.
- No permission (modes 000, 440 and 220, or a file of root with 0644): `KVMFR Device     : PATH`,
  `Failed to open: PATH`, `Permission denied`; then B7 `Failed to map memory`, B8 `Failed to create transport: lgmp`. A
  folder gives the same with `Is a directory`.
- A 0-byte file: `Failed to map the shared memory device: PATH`, `Invalid argument`. A file smaller than the header: B7
  `lgmpClientInit Failed: LGMP_ERR_INVALID_SIZE` (1, 100 and 4096 bytes), B8
  `lgmpClientInit failed: LGMP_ERR_INVALID_SIZE` (up to 9727 bytes; 9728 are enough).
- All of them end with 255 and without a window.
- Any larger size is accepted, also one that is no multiple of a page, and any content: zeros or random bytes. The client
  then waits as usual. In no run did it change size, owner or mode of the file.
- Too small for the resolution is not fatal: B7 `IVSHMEM too small, screen truncated` and `Recommend increase
  size to %d MiB`; B8 `Transport buffer too small, screen truncated`.
- Sources: LG7 common/src/platform/linux/ivshmem.c (lines 55, 137-185) , LG7 client/src/main.c (lines 649, 650,
  1251, 1424) , LG8 client/transports/LGMP/lgmp.c (line 426) , LG8 client/src/main.c (lines 1521, 3642) , Trial B7 ,
  Trial B8
- Design: codes `shm-missing`, `shm-denied`, `shm-empty`, `memory-too-small` (section 4.7).

**F2.9 SPICE errors at the start.** (high; run)
- B7, all without a window and with 255: `Connecting to socket %s:%u`, then a line with the cause, then
  `channel connect failed` and **always** `Failed to connect to spice server`. The causes: `Socket connect failed` (no
  server, closed port); `Invalid spice magic and or version` (another kind of server); `Server reported link error: 7`
  (a password; the client always sends an empty one); `Server reported link error: 5` (only encrypted connections).
- **A server that accepts the connection and says nothing** stops B7 after `Connecting to socket ...`: no window, no
  error, no end in 12 seconds. The source sets no time limit. The first SIGTERM only writes a line, the second one ends
  the client.
- B7 writes `Connecting to socket ...` once. In 220 of the 222 runs with this line the next one followed within 0.06
  seconds. The two others are that silent server and a QEMU that was stopped for 8 seconds: then the start went on by
  itself.
- B8-rc1 opens its window without SPICE and tries again 13 to 17 times a second, also after a refused password, without
  end; its log grows by about 17 MiB an hour. With `spice:waitForServer=no` it ends within 0.4 seconds with
  `SPICE fallback server is unavailable`. A silent server only makes it wait.
- The texts do not depend on the language of the desktop (run with an Indonesian one).
- Sources: PS7 src/ps.c (lines 246, 265) , PS7 src/channel.c , LG7 client/src/main.c (line 1044) ,
  LG8 client/src/fallback.c (lines 38, 39, 500-535) , Trial B7 , Trial B8
- Design: codes `spice-refused`, `spice-password`, `spice-settings` and `spice-silent` (sections 4.6 and 4.7).

**F2.10 Other reasons why the client does not start.** (high; run)
- `WAYLAND_DISPLAY` is not set and there is no X11: `No display servers available, tried:`. The check only looks at
  the variable (issue #1354).
- `WAYLAND_DISPLAY` names no desktop, or `XDG_RUNTIME_DIR` is missing: `Failed to initialize the displayserver backend`.
- No graphics driver: `EGL render failed to start`. After this and after the text before it B7 writes `Disconnected` as
  its last line, like a window that the user closed. `Unable to find a suitable renderer` is in the source of both, but
  came in no run. B8-rc1 can also write `Unable to initialize EGL`, and with `app:renderer=OpenGL`
  `Failed to initialize the displayserver backend` follows it.
- Fonts: without DejaVu Sans Mono both take another font. Without any font B7 aborts with an assertion (-6), and B8 writes
  `Failed to load UI font: DejaVu Sans Mono` (255).
- Started as root: `Do not run looking glass as root!`, 255.
- **B8 mounts a FUSE folder below `$XDG_RUNTIME_DIR` at every start.** Without `/dev/fuse`, without `fusermount3`, or
  when the mount is refused: `Failed to mount the clipboard FUSE filesystem`,
  `Failed to initialize clipboard file transfer`, then a crash (-11). Without `XDG_RUNTIME_DIR`:
  `XDG_RUNTIME_DIR is required for clipboard file transfer`, then the same. Switching the clipboard options off does not
  help. After a forced end the empty folder stays until logout.
- Sources: LG7 client/src/main.c (lines 1220, 1333, 1848) , LG-issue 1354 , LG8 client/src/clipboard_files.c ,
  LG8 client/src/main.c (line 3584) , LG-issue 1353 , Trial B7 , Trial B8
- Design: codes `no-display`, `no-renderer`, `root` (section 4.7). The points about FUSE and fonts of B8: sections 20.2
  and 20.4.

**F2.11 Waiting for Windows and a version mismatch never end the client.** (high; run)
- No answer from the guest: B7 `The host application seems to not be running` and `Waiting for the host application
  to start...`; B8 `The transport source is not available` and `Waiting for the source to start...`.
- **B7 covers the middle of its window with two boxes.** "Host Application Not Running" came 0.4 to 1.4 seconds after
  the waiting line (140 runs, half of them within 0.7 seconds): the source counts 30 rounds of a loop, and every event
  of the desktop ends a round early. After its OK a second box, "Information", explains the capture key. Only a mouse
  click on OK closes a box: Enter, Space, Esc and ScrLk do nothing, and `win:alerts=no` does not help. **Both close by
  themselves when Looking Glass answers.**
- While a box is open, neither keyboard nor mouse reach the VM. After both are closed the keyboard does, and the mouse
  only after ScrLk; GNOME's question ends that first capture, so ScrLk is needed again after Allow (F6.3). With pictures
  from Looking Glass the mouse works without ScrLk. (Run, measured in bytes that reached the VM: 60 mouse movements gave
  0, and 960 after these steps.)
- **While no picture comes from Looking Glass, B7 shows the VM's emulated display by itself**, over SPICE: from one
  second after the start until the first picture, and again after Looking Glass in Windows stopped. It needs an emulated
  display in the VM (upstream documents `vga` for exactly this). So before finalisation the window shows a complete
  Windows desktop even when Looking Glass is missing in Windows, and a look at the window proves nothing. With
  `<model type='none'/>` the window shows only the logo of Looking Glass.
- When Looking Glass already answers in the first second, the emulated display never appears: the picture comes at once,
  or, if Looking Glass sends none (F2.6), only the logo.
- Version mismatch: B7 `The host application is not compatible with this client`, `Expected KVMFR version %d, got
  %d` and `Waiting for you to upgrade the host application`, with a box that shows both versions. B8 `Incompatible %s
  version` and `Please install matching Looking Glass components`. When the right version comes later, both connect by
  themselves.
- When already the LGMP protocol differs, B7 writes these lines, without the versions, only if that is the very first
  answer it gets. A client that was already waiting stays silent and goes on waiting. With the real program of B8-rc1 it
  was silent in both orders (F1.2).
- When SPICE and the shared memory belong to two different VMs, both versions show a box "You have connected SPICE to
  the wrong guest."; B7 then sends no input.
- The lines `Waiting for the host application to start...` come only before the first session of a client. Later it
  waits without any new line.
- B8-rc1: one box "Transport Source Not Available" after 1.6 to 3.2 seconds, which `win:disableWaitingMessage=yes`
  switches off; the box about a wrong version lies behind it. Keys and mouse buttons arrive at once, movements only
  after ScrLk. Without an emulated display the window is black.
- Sources: LG7 client/src/main.c (lines 840, 849, 863-880, 889, 1143-1149, 1440-1512, 1528, 1555, 1567, 1583) ,
  LG7 client/src/core.c , LG7 client/src/app.c (lines 1072-1110) , LG7 doc/install_libvirt.rst (lines 111-124) ,
  LG8 client/src/main.c (lines 2737, 2803-2809, 3961, 3962) , Trial B7 , Trial B8
- Design: starting the client while Windows still boots is harmless (L-D12); the status line, not the picture, says
  whether Looking Glass works (sections 4.6 and 5.4); the clicks in the guide (sections 8.2 and 9); two VMs at the same
  time (section 17).

**F2.12 The log tells who ended the session.** (high; run)
- B7, the SERVER ended it (the VM stopped, the connection was cut, or another SPICE client took over): PureSpice logs
  `Shutdown` in its function `purespice_process`. It was in the log in all 78 runs of this kind, but not always as the
  last line (15 of 78). `failed to process spice messages` came only after an invalid message (one run, without
  `Shutdown`).
- One exception, in one run: Windows named another UUID than the VM's display (F2.11). B7 then left the display by itself:
  `Disconnected` after 0.433 seconds, `Shutdown` after 0.470 seconds, and the window stayed open with the picture. So the
  two texts told the truth in 79 of 80 runs.
- B7, the client closed it itself (window closed, ScrLk+Q, or SIGTERM, which first logs `Caught signal, shutting
  down...`): PureSpice logs `Disconnected` in `purespice_disconnect`, and neither of the two texts above.
- B7 can also end by itself: `lgmpClientProcess Failed: LGMP_ERR_QUEUE_TIMEOUT` (the program in Windows drops a client
  that takes no data for one second; seen after 1.5 seconds, not after 0.9), `Unsupported frameType` (seen), or
  `renderer failed to configure format`, `renderer on frame returned failure`, `failed to allocate ... bytes for cursor`
  (read). It then closes SPICE like a window that the user closed: `Disconnected`, exit code 0. Only these lines tell
  the two apart.
- With `spice:enable=no` a client that is closed while it waits ends with 255 and without any SPICE line.
- B8 logs `Disconnected` in both cases. What tells them apart is `SPICE fallback transport session disconnected`,
  which appeared after it in all 9 runs in which the server ended the connection, and in no other.
- Sources: PS7 src/ps.c (lines 331, 351, 551) , LG7 client/src/main.c (lines 420-427, 603-611, 1050-1108) ,
  LG7 host/src/app.c (lines 55, 62) , PS8 src/ps.c (lines 460, 866-874) , LG8 client/src/fallback.c (lines 255-269,
  457-480) , LG8 client/src/main.c (line 2636) , Trial B7 , Trial B8
- Design: the rules that explain an exit (section 4.6).

**F2.13 The client ends when the VM stops and stays when Windows restarts.** (high; run with a QEMU without Windows)
- Losing an established SPICE connection ends the client in both versions, and it never reconnects SPICE by
  itself. With `spice:enable=no` the client would never end.
- A Windows restart keeps the QEMU process and SPICE. The client logs `Waiting for the host to restart...` and connects
  again by itself; the window stays. If Looking Glass in Windows never comes back, that line stays the last one. A reset
  of the VM does not end the client.
- When the program that started the client ends, client and window stay. When the desktop ends, the client ends (1).
- When QEMU itself crashes, the client ends in the same way as at a normal stop. libvirt then reports the state "shut
  off" with the reason "crashed". During a normal stop it can report "shutting down" for a while before "shut off". (The
  part about libvirt is read.)
- Sources: LG7 client/src/main.c (lines 1074-1081, 1528, 1745-1775) , LG8 client/src/fallback.c , LG8 client/src/main.c ,
  LV src/qemu/qemu_driver.c (lines 4037-4043) , Trial B7 , Trial B8
- Design: no process has to be ended when the VM stops, and none restarted after a Windows restart (L-D14); the end of
  the client is judged with the state of the VM and its reason (section 4.6).

**F2.14 Nothing stops a second client.** (high; run)
- Neither version has a single-instance lock. The second client takes over SPICE (F3.1), and that ends the first. With
  `spice:enable=no` for the second one both show the picture.
- One SIGTERM ends the client cleanly: B7 within 0.12 seconds while waiting (34 runs) and 0.65 seconds in a session (53
  runs). A second one forces it (-15), and is needed while B7 waits for a silent SPICE server (F2.9).
- Sources: LG7 client/src/main.c (intHandler) , LG8 doc/input.rst , SPS reds.cpp , Trial B7 , Trial B8
- Design: "already open" handling (section 4.6). A forgotten client after a blueVM restart does no harm.

**F2.15 Keys.** (high; run with B7, except the microphone)
- ScrLk captures and releases keyboard and mouse; holding it shows the key help. ScrLk+Q quits, +F full screen,
  +D frame rates, +T timing graphs, +I guest input on or off, +E microphone.
- B7: ScrLk+V stops and starts the video of Looking Glass while it is connected. With an emulated display in the VM the
  window then shows that display. The log has no line for it.
- **B8-rc1: ScrLk+V stops the video, but the window keeps the last picture** and does not show the emulated display.
- Without a ScrLk key: `[input]` `escapeKey=KEY_RIGHTCTRL` (for example) in the user's `client.ini`.
- Sources: LG7-doc usage/ , LG8 doc/input.rst , LG7 client/src/config.c , LG7 client/src/keybind.c (line 132) ,
  LG7 client/src/app.c (lines 1044-1070) , Trial B7 , Trial B8
- Design: the status text and the guide (sections 4.6 and 9).

**F2.16 Windows writes part of the log, and can make it grow without end.** (high; the names and the limit run, the rest
read in the source)
- The client prints names from the shared memory as they are, line breaks included: the version, the CPU model, the
  name of the capture method and of the operating system, and at a mismatch the version. So Windows can add any line it
  likes, also one that looks like an error of the client. Run with names that held line breaks.
- The first of these texts always comes after one of two lines that the client itself prints: `Guest Information:` or
  `Expected KVMFR version`. Before them only the client and QEMU's SPICE server write into the log. Errors at the start
  of the client therefore stand before them.
- **QEMU's SPICE server writes earlier:** the client prints the name and the UUID of the VM as the server sends them
  (`Guest name: ...`). In all 213 runs of B7 with these lines they stood behind `Connecting to socket`. A wrong setting,
  a settings file that cannot be read and a missing memory file end the client before that line (9 runs).
- The number and the length of the records in the shared memory come from Windows, every unknown record prints a line,
  and a changed session number starts the output again. So Windows can fill the log without end. In the run with 1.2
  million such records the last line that tells a status stood at 0.396 seconds, and the lines `Unhandled KVMFRecord type:
  99` went on until the log was full. One has 107 bytes, so 612 of them fill 64 KiB.
- **A size limit for files (`RLIMIT_FSIZE`) works** (run): with 64 MiB and the signal ignored the log of B7 stopped at
  exactly 67,108,864 bytes after 11 seconds of a flood of lines, and the client went on. With the signal's normal effect
  the client was killed (-25). The limit also counts for the picture buffer of the window when the processor draws it, 4
  bytes for each pixel: with 1 MiB B7 crashed, with 3 MiB B8-rc1.
- Sources: LG7 client/src/main.c (lines 1555-1570, 1589-1727, 1745-1775) , LG7 common/src/debug.c ,
  https://github.com/gnif/PureSpice/blob/5e844a62878c74eda556009b91d6c7f1098cf3d2/src/channel_main.c (line 168) , Trial
  B7 , Trial B8
- B8-rc1 prints the same kind of lines, its second marker is `Expected version:` (LG8 client/src/main.c, lines 2804,
  4016-4060).
- Design: start errors count only before the first of the two lines, and errors about settings only before
  `Connecting to socket`; that no line tells a status is alone no reason to end the client; text from the log is cleaned
  before it is shown, and the log has a size limit (sections 4.6, 4.7 and 10).

**F2.17 B8-rc1 says many things in other words.** (high; run)
- Of the 22 texts that blueVM looks for in a log of B7, 12 are the same in B8-rc1, 9 are different, and one never
  appeared:

  | Meaning | B7 | B8-rc1 |
  |---|---|---|
  | waiting | `Waiting for the host application to start...` | `Waiting for the source to start...` |
  | wrong version | `Waiting for you to upgrade the host application` | `Please install matching Looking Glass components` |
  | first line before a text from Windows | `Expected KVMFR version` | `Expected version:` |
  | too little memory | `IVSHMEM too small, screen truncated` | `Transport buffer too small, screen truncated` |
  | the server ended it | `Shutdown`, `failed to process spice messages` | `SPICE fallback transport session disconnected` |
  | an error of LGMP | `Failed: LGMP_...` | `failed: LGMP_...`, also for errors after which it goes on |
  | no SPICE server | `Failed to connect to spice server` | `SPICE fallback server is unavailable`, only with `spice:waitForServer=no` |
  | no memory file | `Invalid path to the ivshmem file` | `Invalid path to the shared memory file` |

- `Disconnected` means "the user closed it" in B7 and stands in both cases in B8-rc1 (F2.12).
- Without an option against it, B8-rc1 asks Windows for the size of its own window: 1920x1080 became 1024x731 0.7
  seconds after the first picture (run with a test sender that follows the request).
- The texts of a final B8 can differ again.
- Sources: Trial B8 , LG8 client/src/main.c , LG8 client/src/fallback.c
- Design: rules are data of one version (L-D21); v1 does not interpret the log of another version (L-D1); the rules of
  B8-rc1 (section 20).

---------------------------------------------------------------------------------------------------

## 3. SPICE, sound, clipboard, input and virt-manager's console

**F3.1 The SPICE server serves one client; the newest wins.** (high; run)
- spice-server 0.16.0: every new main connection first drops the existing one, unless an experimental environment
  variable is set. Run with two Looking Glass clients of each version: the first one ends at once. (virt-manager's console
  as the second program was not tried.)
- Sources: SPS reds.cpp (lines 93, 1807, 1808, 3448) , https://www.spice-space.org/multiple-clients.html , Trial B7 ,
  Trial B8
- Design: the console and the Looking Glass client exclude each other (L-D13).

**F3.2 Where libvirt puts SPICE, and who can connect.** (high)
- Default address 127.0.0.1, ports 5900 to 65535. With autoport the port exists only in the live XML of the running
  VM and can change at every start.
- Without a `passwd` attribute QEMU runs SPICE without authentication: every local account can connect.
- The automatic unix socket lies in a directory that the desktop user cannot enter.
- virt-manager also offers "All interfaces" (0.0.0.0) as the address. Fedora Workstation's own firewall zone lets the
  network reach the ports 1025 to 65535, so such a display without a password is open to the local network. (Which zone
  is active on the reference PC was not readable.)
- Sources: LV src/qemu/qemu_command.c , LV src/qemu/qemu.conf.in , LV src/qemu/qemu_process.c ,
  https://libvirt.org/formatdomain.html#graphical-framebuffers , virtManager/device/gfxdetails.py (lines 105-107,
  repository) , /usr/lib/firewalld/zones/FedoraWorkstation.xml on the reference PC (firewalld 2.5.2-1.fc45)
- Design: the address and port are read at each start, and only an address of this computer itself is accepted (L-D4,
  section 4.4); security model, point 4 (section 10).

**F3.3 What the client accepts as a SPICE address.** (high; run)
- Only a numeric IPv4 address, or a unix socket path with port 0. B7 does not check the conversion, so a host name
  silently becomes 0.0.0.0, which Linux takes for this computer (run). There is no IPv6, no TLS, no password option and no
  way to hand over an open connection. What the client writes when the server asks for a password or for encryption: F2.9.
- Sources: PS7 src/ps.c (lines 236-256) , PS8 src/ps.c (lines 298-325) , Trial B7 , Trial B8
- Design: `spice_endpoint()` and its messages (section 4.4).

**F3.4 virt-manager's console connects by itself.** (high)
- Opening the VM window connects the console. After a clean disconnect it shows "Viewer was disconnected." and the
  next refresh connects again, unless the per-VM setting `autoconnect` is off; then it shows a Connect button.
- The setting's own description names this use: "if they prefer to use another viewer app for their VMs, and don't
  want virt-manager to interfere". `vmmDomain.set_console_autoconnect()` writes it; -1 means the global default.
- An open VM window does not notice a change of the setting for its menu item, because upstream listens to the
  wrong key (`/resize-guest`). The next connection attempt reads the new value.
- Sources: virtManager/details/console.py (`_init_viewer`, `_close_viewer`) , virtManager/object/domain.py ,
  data/org.virt-manager.virt-manager.gschema.xml (repository, commit 94adce003)
- Design: L-D13.

**F3.5 The console of a VM without an emulated display shows no picture.** (medium: code path read, not run)
- With `<video><model type='none'/>` no SPICE display channel arrives, so the console page keeps the text
  "Connecting to graphical console for guest" while its SPICE session stays open. It is not a black picture.
- The console takes keyboard and mouse through the widget that shows the picture. Without the picture there is
  no input either.
- Sources: virtManager/details/console.py , virtManager/details/viewers.py (repository)
- Design: the texts that say "stays black" are corrected (L-D18); the console must not hold SPICE (L-D13); what
  remains without the client (section 8.3).

**F3.6 Sound comes over SPICE.** (high)
- B7, and B8 with `spice:usbAudio=no`: sound card `ich9` with `<audio type='spice'>`, stereo, 16 bit, 48 kHz.
  This is what the blueVM profile has.
- B8's default is a virtual USB sound card, which needs an unused `<redirdev bus='usb' type='spicevmc'/>`. The profile
  has none. Run with B8-rc1 built with `usbredir-devel`: then no sound channel is used at all, and no line in the log
  says so; `spice:usbAudio=no` brings the sound of SPICE back. A client built without `usbredir-devel` uses the sound of
  SPICE by itself. (Only the channels were seen; nobody heard a sound.)
- The microphone works only through PipeWire, and the client asks before it uses it (`audio:micDefault` =
  prompt).
- Sources: LG7-doc install_libvirt/ , LG8 doc/audio.rst , virtinst/bluevm/profile.py (repository) , Trial B8
- Design: nothing to do with B7 (L-D17). For B8 the option of section 20.3.

**F3.7 Clipboard.** (high)
- B7: over SPICE, needs the channel `com.redhat.spice.0` in the VM (the profile has it) and the SPICE agent in
  Windows. Text and images, no files. B8: over the shared memory, with files.
- Switches in `client.ini`: B7 `[spice] clipboardToLocal`, `clipboardToVM` and `clipboard` for both ways; B8
  `[clipboard] toLocal` and `toVM`, while `[spice] clipboard` stops only the way over SPICE. (Read; no clipboard was
  used in the trial.)
- Sources: LG7-doc install_libvirt/ , LG7 client/include/interface/displayserver.h , LG7 client/src/config.c ,
  LG8-doc input/ , LG8 client/src/config.c (lines 485, 494)
- Design: nothing to add to the profile (L-D17); the lines for `client.ini` in the guide (sections 9 and 20.7).

**F3.8 Keyboard and mouse.** (high)
- B7 sends them over SPICE. The docs ask for a virtio keyboard and mouse with the `vioinput` driver and for no
  tablet device, which is what the blueVM profile has. B8 brings its own input devices.
- With B7, tapping the Windows key alone does not open the Start menu (reported 2026-10-03, cause visible in the
  source); Windows key plus a letter works.
- A pointer at the wrong place comes from the mouse acceleration of Windows; the documented fix is to switch off
  "Enhance pointer precision".
- Sources: LG7-doc install_libvirt/ , LG7-doc faq/ , LG-issue 1341 , PS8 src/channel_inputs.c (lines 103-150)
- Design: L-D16; a known limit in the guide.

**F3.9 The virtio-win guest tools bring everything B7 needs in Windows.** (high)
- `virtio-win-guest-tools.exe` in the root of the virtio-win ISO installs `vioinput`, `vioserial` and the SPICE
  agent. The docs of Looking Glass warn against installing the SPICE agent twice.
- Sources: https://github.com/virtio-win/virtio-win-guest-tools-installer , LG7-doc troubleshooting/
- Design: the Windows part of the guide uses this installer and no second one (section 9).

**F3.10 The SPICE agent may make the mouse useless in the console window once a second display exists.** (medium: known
upstream for another emulated display; not confirmed for blueVM's profile)
- An upstream report describes Windows 10 with QXL and one passed-through NVIDIA card: mouse actions in the console have
  no effect until the agent's service is stopped. It was closed on 2024-09-08 with a change of 2024-08-30, but the
  newest release of the agent is still v0.10.0 (2019-04-23), and the virtio-win packaging takes 0.10.0.
- blueVM uses `vga`, not QXL, so the cause named there does not apply. But v0.10.0 places the pointer on the first
  display of Windows' own list; if that is an output of the NVIDIA card, the pointer is out of sight.
- The Looking Glass client does not depend on this: B7 switches the mouse to relative movements, which do not go through
  the agent. But before Looking Glass answers, the movements reach the VM only after OK in both boxes and ScrLk (run,
  F2.11). Without these clicks the mouse looks dead there too.
- Sources: https://gitlab.freedesktop.org/spice/win32/vd_agent/-/issues/13 (2020-03-11 to 2024-09-08) ,
  https://lists.freedesktop.org/archives/spice-devel/2020-September/051827.html ,
  https://gitlab.freedesktop.org/spice/win32/vd_agent/-/tags (read 2026-12-22) , LG7 client/src/main.c (line 889) ,
  Trial B7
- Design: a question for the hardware (HL-17) and a way out in the guide: "Open VM Screen", with its clicks (section 9).

---------------------------------------------------------------------------------------------------

## 4. The shared memory file

**F4.1 libvirt fixes the path and does nothing to the file.** (high)
- `<shmem name='looking-glass'>` with the model `ivshmem-plain` always means `/dev/shm/looking-glass`. There is no
  attribute for another path, an owner or a label. libvirt neither creates nor labels nor removes the file.
- libvirt gives QEMU a private /dev but keeps the host's own /dev/shm in it, so every VM sees the same directory.
- Sources: LV src/qemu/qemu_command.c (line 9345) , LV src/security/security_selinux.c , LV src/security/security_dac.c ,
  LV src/qemu/qemu_namespace.c , https://libvirt.org/formatdomain.html#shared-memory-device
- Design: the file has to be prepared outside libvirt (L-D6).

**F4.2 If the file is missing, QEMU makes one that the client cannot use.** (high; the client's part run)
- QEMU opens the path read-write; if it is missing it creates it with mode 0644. Under libvirt it belongs to
  qemu:qemu and gets the label `system_u:object_r:svirt_tmpfs_t:s0`.
- A normal user may read this file but not write it, so the client fails with `Permission denied` (run with a file of
  another account and mode 0644, F2.8).
- Sources: QE system/physmem.c (lines 1639, 1669) , LV src/qemu/qemu_process.c (line 8403) , policy query on the
  reference PC (selinux-policy 45.23-1.fc45) , https://discussion.fedoraproject.org/t/208831 (2026-11-20) , Trial B7 ,
  Trial B8
- Design: state `unprepared` (section 4.3); the start is not blocked (L-D9).

**F4.3 The file keeps the last pictures until the next restart; with B7 the file that QEMU makes never gets any.** (high,
the second part derived)
- Nothing empties or removes the file when the VM stops, and QEMU does not clear an existing file either. So the last
  pictures of the Windows desktop stay in memory, for everybody who may read the file and for the next VM that uses it.
- The file of F4.2 has the mode 0644, so every ordinary login can read it. But with B7 no picture comes into it: the
  program in Windows takes and writes pictures only while a client is subscribed, and a client subscribes by writing
  into the file, which that mode does not allow.
- With B8 this is different (read, not run): its driver writes pictures from the moment it has opened the shared memory.
  Without a subscribed client it only leaves out the message about them; the picture itself is copied all the same. So
  QEMU's own file gets pictures that every account can read.
- A file that others may read AND that this user can write, for example one made by hand with mode 0666, does show
  every account the picture.
- Sources: F4.2 , QE system/physmem.c (lines 1756-1766, 2361-2363) , LV src/qemu/qemu_process.c , LG7 host/src/app.c
  (lines 982-992, 1012-1017) , https://github.com/gnif/LGMP/blob/de89c63bfe5e31f4ff83ea999c17022e235d96e4/lgmp/src/host.c
  (lgmpHostQueuePost) , LG8 idd/LGIdd/transport/CFrameHub.cpp (lines 75-141) , LG8
  idd/LGIdd/capture/CFrameScheduler.cpp (lines 609-618) , LG8 idd/LGIdd/transport/lgmp/CLGMPFrameTransport.cpp (lines
  334-412, 979-1080)
- Design: when the start gate warns that others can read the picture (sections 5.1 and 20.5); what stays in memory
  (section 10); bluevm-host never copies the content (L-D6).

**F4.4 What QEMU does with an existing file.** (high)
- Empty: QEMU extends it to the size in the VM definition. Smaller and not empty: the VM does not start, with
  `backing store size 0x... is too small for 'size' option 0x...`. Larger: accepted; only the first part is used.
- A file that is larger than the memory of the VM does not disturb the client: pictures came through the first 32 MiB of
  a 64 MiB file with B7, and a normal session worked with B8-rc1 (run). B8 keeps a recovery area in the last 64 KiB,
  which it does not find then (read).
- Sources: QE system/physmem.c (lines 1764, 2336-2343) , LG8 client/transports/LGMP/lgmp.c , Trial B7 , Trial B8
- Design: the prepared file is empty, so it fits every size once per boot (L-D6); state `too-small`. A larger file needs
  no state of its own (sections 4.3 and 20.5).

**F4.5 The client needs read and write access.** (high; run)
- It opens the path with `O_RDWR`, without `O_CREAT`, and maps the whole file. With only one of the two rights it says
  `Permission denied` (run, both versions). A file with owner `qemu`, a group of the user and mode 0660, as section 6 of
  the design makes it, works (run without SELinux).
- Sources: LG7 common/src/platform/linux/ivshmem.c , LG8 common/src/platform/linux/ivshmem.c (lines 161-182) , Trial B7 ,
  Trial B8
- Design: the group gets `rw` (L-D8).

**F4.6 The preparation that upstream documents does not work on Fedora with SELinux enforcing.** (high, derived)
- Upstream: a file in `/etc/tmpfiles.d/` with `f /dev/shm/looking-glass 0660 user kvm -`.
- Fedora's policy has no default label for files in /dev/shm (`<<none>>`), so the file keeps `tmpfs_t`. QEMU's
  domain `svirt_t` may not open such a file, so the VM would not start: `can't open backing store
  /dev/shm/looking-glass for guest RAM: Permission denied`. A Fedora bug of 2020 shows this denial.
- The page has no SELinux advice.
- Sources: LG7-doc ivshmem_shm/ , LG8-doc ivshmem_shm/ , policy query and `matchpathcon` on the reference PC ,
  QE system/physmem.c (line 2391) , https://bugzilla.redhat.com/show_bug.cgi?id=1830091 (2020)
- Design: upstream's line alone is rejected (L-D6); state `bad-label` blocks the start (L-D9).

**F4.7 The labels that work.** (high)
- `svirt_t` may open, read, write and map files with the types `svirt_image_t` and `svirt_tmpfs_t`, without a
  boolean and without a policy module. libvirt's own guide names the first: "Shared, write access - use the
  svirt_image_t:s0 label (ie no Multi-Category Security (MCS) value appended)", plus access for the user or group
  qemu.
- A file that an ordinary root shell creates in /dev/shm gets `user_tmp_t`, which `svirt_t` may not open.
- Sources: LV docs/kbase/qemu-passthrough-security.rst , policy query on the reference PC (selinux-policy 45.23-1.fc45)
- Design: the label of the prepared file (L-D6).

**F4.8 systemd-tmpfiles can create the file with owner, mode and label.** (high; as root and at boot in a VM, not yet on the
reference PC)
- A line of type `f` creates the file exclusively. If it exists as a regular file, owner, group and mode are set
  again and the content is kept. A line of type `t` sets extended attributes, `security.selinux` included. For one
  path the order of the operations is fixed: `f` first, then `t`.
- Tested on the reference PC as a normal user, on a scratch tmpfs path, with the group `wheel` and the label
  `system_u:object_r:svirt_image_t:s0`: exit 0, mode 0660, group wheel, the label set, size 0; a second run
  changed nothing and kept the same inode. With an unknown user name: message `Failed to resolve user`, exit 65,
  no file. With `--graceful` the file is made without the ownership.
- Run as root in a Fedora 45 VM on 23 December 2026 (systemd 262-3.fc45, selinux-policy 45.23-1.fc45, enforcing),
  with the two lines of section 6.1: `qemu:wheel 0660 system_u:object_r:svirt_image_t:s0`, size 0, at once and again
  after a restart, without an SELinux denial. A new file of root with mode 0600 keeps its inode and gets the rest.
- The exit status alone proves little (same run). It is 65 for a wrong line, but the good lines run all the same, so a
  file can be there. It is 73 when the name is a link, a directory, a FIFO or a socket, which stays but gets the label;
  the target of a link is not touched. It is 73 too for a label that the policy does not know, and then the file has
  the right owner and mode and the wrong label. It is 0 for somebody else's regular file, also one with a second name:
  that is taken over with its content.
- The installed policy lets `systemd_tmpfiles_t` relabel from `tmpfs_t` and `user_tmp_t` to `svirt_image_t`. Started
  from a root shell the program stays in `unconfined_t`, which may do the same.
- As root in a Fedora 45 VM (23 December 2026; the same versions, SELinux enforcing) the two lines of section 6.1 gave
  `qemu:wheel`, 0660, `svirt_image_t` and size 0 at once, and again after a restart, without an AVC. An empty file that
  root had made with `O_EXCL` was taken over with the same inode. So was a regular file of somebody else, content included.
- Exit codes there: 0; 1 when the tmpfiles.d file is missing; 65 for a wrong line, an unknown user or an unknown group; 73
  when the path is a link, a folder, a FIFO or a socket ("exists and is not a regular file"), and when the policy does not
  know the label. Every message is one line on stderr and begins with the file and its line number, or names the path.
- An exit code says less than it seems. With 65 the other lines have run all the same, so the file can be there. With 73 for a
  link or a folder the `t` line has still set the label on it. Exit 0 also comes when the file is not there and only the `t`
  line exists.
- Sources: SD src/tmpfiles/tmpfiles.c , SD man/tmpfiles.d.xml , tests and policy query on the reference PC
  (systemd 262-3.fc45) , a recording of 20 cases as root in a VM, kept outside this repository, with 18 of its answers in
  tests/data/bluevm/tools/tmpfiles-shared-memory.json
- **On the reference PC** (23 December 2026) `bluevm-host setup-looking-glass` replaced the file that QEMU had made
  (0644 qemu:qemu, `svirt_tmpfs_t`) by the prepared one: `qemu:wheel`, 0660, `svirt_image_t`, size 0. With Windows running it
  had 32 MiB and the same owner, mode and label, without an AVC about it.
- Design: the two lines of section 6.1; the step checks the result itself (section 6.3). HL-2 repeats the run after a
  restart of the reference PC.

**F4.9 At boot two services create files below /dev before any user can log in.** (high)
- `systemd-tmpfiles-setup-dev-early.service` runs `systemd-tmpfiles --prefix=/dev --create --boot --graceful`,
  `systemd-tmpfiles-setup-dev.service` runs the same without `--graceful`. Both are ordered before `sysinit.target`.
  Exit code 65 counts as success, so a bad line does not stop the boot.
- With the lines of section 6.1 no line of the journal names the file after a restart (run in the VM of F4.8). The
  journal of `systemd-tmpfiles` is not empty, though: Fedora 45 itself has two messages "Duplicate line for path" there,
  for /var/lib/systemd and /var/log.
- When the user of a line does not exist, for example after QEMU was removed, the first service makes the file all the
  same, as root:wheel with mode 0660 and the right label (run in the VM).
- The same lines also run in between: a trigger of the systemd package calls `systemd-tmpfiles --create` after every
  package change that touches /usr/lib/tmpfiles.d, blueVM's own updates included. A line of type `f` takes over an
  existing regular file and sets owner and mode without asking who made it.
- Seen in the VM of F4.8: a healthy Fedora 45 has two messages of systemd-tmpfiles in the journal of every boot ("Duplicate line
  for path ..." about Fedora's own files). So only a line that names Looking Glass's file means something. When the user `qemu`
  does not exist, the early service makes the file as `root:wheel` with the right mode and label, the journal has
  "Failed to resolve user", and no unit fails.
- Sources: unit files on the reference PC (systemd 262-3.fc45) , `rpm -q --filetriggers systemd` there ,
  SD src/tmpfiles/tmpfiles.c (fd_set_perms)
- Design: the file exists at every boot without a new service (L-D6). When it is missing or different in between, the
  user runs the command again and does not wait for systemd (sections 5.1 and 6.1).

**F4.10 Which tmpfiles.d directory, and what happens when two files name the same path.** (high)
- systemd reads `/etc/tmpfiles.d`, `/run/tmpfiles.d`, `/usr/local/lib/tmpfiles.d` and `/usr/lib/tmpfiles.d`. Files are
  sorted by name across all directories; for a conflict the earliest name wins and the other line is logged as an
  error. "Files in /etc/tmpfiles.d are reserved for the local administrator."
- Of two files with the same NAME only one is read. A file in /etc/tmpfiles.d or /run/tmpfiles.d replaces the one in
  /usr/local/lib/tmpfiles.d, and that one replaces the one in /usr/lib/tmpfiles.d (tested with
  `systemd-tmpfiles --root=... --cat-config` on scratch files). A name that is a directory, a FIFO or a link to
  nothing is passed over, and the file of that name in a later directory is read. A link to /dev/null switches that
  file off (same test).
- Lines that change files come after those that create them. Seen in the VM of F4.8: a line of a type that takes patterns,
  such as `z /dev/shm/looking* 0600 root root -`, runs after the `f` line and wins, whatever the name of its file is, and
  nothing is logged. With the file as an argument only that file is read, so a conflict shows only at the next boot.
- On the reference PC no file names /dev/shm, and `/usr/local/lib/tmpfiles.d` does not exist yet. The policy lets
  `systemd_tmpfiles_t` read files with the label `lib_t`, which this place gets. One file is for root only, so a
  normal user cannot tell what is in it: `/usr/lib/tmpfiles.d/audit.conf` (0640, audit-4.2.1-2.fc45).
- Sources: tmpfiles.d(5) of systemd 262-3.fc45, test, `matchpathcon` and policy query on the reference PC
- Design: location of the file and the refusal `other-tmpfiles-entry` (section 6.2).

**F4.11 dracut copies /etc/tmpfiles.d into the boot image.** (high)
- dracut 111's module `11systemd-tmpfiles` adds the two services of F4.9 to the initramfs and, for a host-only
  image, every `/etc/tmpfiles.d/*.conf`. Fedora builds host-only images. `/usr/local/lib/tmpfiles.d` is not copied.
- So a line in /etc/tmpfiles.d would also run before the SELinux policy is loaded, and it would stay active from an
  old boot image after a rollback.
- Sources: /usr/lib/dracut/modules.d/11systemd-tmpfiles/module-setup.sh and /usr/lib/dracut/dracut.conf.d/01-dist.conf
  on the reference PC (dracut 111-4.fc45)
- Design: the file goes to `/usr/local/lib/tmpfiles.d` (L-D6).

**F4.12 Root cannot simply write to somebody else's file in /dev/shm.** (high)
- `fs.protected_regular` is 1 on the reference PC. In a sticky, world-writable directory an open with `O_CREAT` fails
  with EACCES when the file belongs to somebody else, for root too. An open without `O_CREAT` (QEMU, the client) is
  not affected.
- Sources: KN fs/namei.c (lines 1410-1453) , KN Documentation/admin-guide/sysctl/fs.rst , `sysctl` on the reference PC
- Design: bluevm-host removes the old name and creates a new file with `O_EXCL` (section 6.3).

**F4.13 A file owned by the desktop user disappears at logout.** (high)
- logind's `RemoveIPC=` is on by default: at the last logout of a normal user every file of that user in /dev/shm is
  deleted. Files of root and of system users are left alone.
- **For this logind looks at every name in /dev/shm, and the policy does not let it look at the prepared file** (run in a
  Fedora 45 VM, 23 December 2026): one AVC (`systemd_logind_t`, `getattr` on `svirt_image_t`, permissive=0) and the line
  `Failed to stat() POSIX shared memory segment /dev/shm/looking-glass: Permission denied` at each last logout. It does no
  harm: logind went on with the next name, removed the user's own files before and after it, and the prepared file
  stayed. Asked through /sys/fs/selinux/access, the policy of the reference PC lets logind look at `svirt_tmpfs_t`, the
  label of the file that QEMU makes itself, and lets `svirt_t` and `systemd_tmpfiles_t` do with that type all that
  section 6 needs (finding LG-2 in PROGRESS).
- Sources: SD src/shared/clean-ipc.c (lines 23-31, 217-291) , SD man/logind.conf.xml , logind.conf on the reference PC
- Design: the owner is the system user `qemu`, not the desktop user (L-D6).

**F4.14 Users and groups.** (high)
- Fedora runs the system QEMU as qemu:qemu (107:107). `qemu` is also a member of `kvm`. libvirt reports the
  user in its capabilities (a `baselabel` of the DAC model, for example `+107:+107`) and starts QEMU with all groups
  of that user.
- The owner's account on the reference PC is only in the group `wheel` (10), whose members may use sudo. The groups
  `libvirt` and `kvm` do not contain it.
- Sources: /etc/passwd, /etc/group, /usr/lib/sysusers.d/qemu.conf and libvirt-qemu.conf on the reference PC ,
  virtinst/capabilities.py (`get_qemu_baselabel`, repository) , LV src/security/security_dac.c (line 535)
- Design: access for the group `wheel` (L-D8); how the start gate learns QEMU's user and groups (section 4.3).

**F4.15 SELinux does not stop the client.** (high)
- A normal Fedora login runs as `unconfined_t` and may open files with both labels of F4.7 (tested with scratch
  files). Accounts mapped to confined SELinux users may not.
- Sources: test and policy query on the reference PC (selinux-policy 45.23-1.fc45)
- Design: no policy change (L-D6).

**F4.16 Owner, mode, size, label and ACL can be read without access to the content.** (high)
- `lstat`, `security.selinux` and `system.posix_acl_access` are readable for a normal user even when the file has mode
  000 (tested on tmpfs). `access(R_OK|W_OK)` takes ACLs into account.
- Sources: test on the reference PC
- Design: the start gate and the preview of `setup-looking-glass` need no root and never read a picture (sections 4.3
  and 6.2).

**F4.17 The file must stay on a file system in memory.** (medium, derived)
- The memory of the device is also mapped for the passed-through GPU. The kernel refuses such long-term pins for
  shared, writable files on disk file systems, and QEMU would stop with a DMA mapping error. tmpfs is fine.
- Sources: KN mm/gup.c (lines 1182-1225) , QE hw/vfio/listener.c , https://bugzilla.redhat.com/show_bug.cgi?id=1830091
- Design: no other place than /dev/shm is offered (L-D5).

**F4.18 Size for a resolution.** (high)
- B7, SDR: width x height x 4 x 2 bytes, in MiB, plus 10, rounded up to a power of two. HDR doubles the first part.
  B8: `3 * height * (256 * ceil(4 * width / 256))` bytes plus 4 MiB, rounded up.
- 1920x1080: 32 MiB in both for SDR; 64 MiB for HDR with B7. 2560x1440: 64 MiB and 3840x2160: 128 MiB in both.
  The refresh rate plays no part.
- These sizes are generous: 2560x1440 still fitted into 32 MiB with both versions, 2560x1600 and 3840x2160 did not (run
  with Looking Glass's program for Linux and the test senders). B8's driver leaves out every resolution that does not
  fit (read).
- Changing the size needs a full stop and start of the VM.
- Sources: LG7-doc install_libvirt/ , LG8-doc install_libvirt/ , virtinst/bluevm/profile.py (`looking_glass_shmem_mib`) ,
  Trial B7 , Trial B8
- Design: the profile needs no change (L-D17); HDR stays off with B7 (section 9).

**F4.19 This file is not separated between VMs or between the user's programs.** (high)
- With the level `s0` every VM process on the host could open the file; libvirt's guide says so for shared labels. Every
  normal program of the desktop user has the same access as the client. In B8 the same memory also carries keyboard,
  mouse and clipboard.
- A Flatpak app sees /dev/shm only with the permission `--device=shm`.
- Sources: LV docs/kbase/qemu-passthrough-security.rst , LG8-doc overview/ , LG8-doc input/ ,
  https://docs.flatpak.org/en/latest/sandbox-permissions.html (read 2026-12-22)
- Design: stated in the security model (section 10); one Looking Glass VM at a time (L-D17).

---------------------------------------------------------------------------------------------------

## 5. The kernel module kvmfr

**F5.1 There is no Fedora package, only a DKMS recipe in the source archive.** (high)
- Version 0.0.12, the same code in B7 and B8-rc1. Fedora has `dkms` and `akmods`, but no kvmfr package, and its
  packaging rules do not allow kernel modules outside the kernel package (the last point only from a search excerpt).
- Sources: https://github.com/gnif/LookingGlass/tree/B8-rc1/module , LG8-doc ivshmem_kvmfr/ ,
  https://mdapi.fedoraproject.org/f45/pkg/kvmfr (400, 2026-12-22)
- Design: not in v1 (L-D5, O-L3).

**F5.2 With Secure Boot it needs a signing key of its own in the firmware.** (high)
- Secure Boot is on and the kernel is in lockdown mode on the reference PC, so a module without a signature from a known
  key does not load. DKMS signs with a key of its own that the owner has to enrol: a command with a password, a
  restart, and the blue MOK Manager screen (with a QWERTY keyboard). The module has to be rebuilt for every kernel.
- Sources: `mokutil --sb-state` and /sys/kernel/security/lockdown on the reference PC , KN kernel/module/signing.c ,
  https://github.com/dkms-project/dkms (README, read 2026-12-22)
- Design: L-D5, O-L3.

**F5.3 libvirt has no support for it.** (high)
- The `<shmem>` element cannot name `/dev/kvmfr0`. It needs raw QEMU arguments in the VM and a change of
  `cgroup_device_acl` in `/etc/libvirt/qemu.conf` that applies to ALL VMs; once it is set, /dev/kvm must be listed too.
- The maintainer wrote on 2025-09-15 that the module "will never be merged upstream". libvirt's notes up to 12.10.0 do
  not mention it.
- Sources: LG8-doc ivshmem_kvmfr/ , LV src/qemu/qemu_namespace.c (line 212) , LV src/qemu/qemu.conf.in (lines 609-622) ,
  LG-issue 1202
- Design: L-D5; blueVM's tests forbid the `qemu:` namespace in the profile today.

**F5.4 What it would gain is known only in words.** (high that no figure was found)
- B7 docs, for a host that draws with an integrated GPU: DMABUF with the KVMFR module is "considered a requirement for a
  decent experience". B8-rc1 docs: it "can reduce CPU work and avoid an extra system-memory copy"; without it Looking
  Glass "still works, but uses more CPU and memory bandwidth".
- No measurement for amdgpu at 1080p and 144 Hz was found.
- Sources: LG7-doc requirements/ , LG8-doc requirements/ , LG7 client/src/main.c (line 553)
- Design: an honest performance risk that is measured before anything else is decided (L-D19, O-L3).

**F5.5 What the plain file costs.** (medium: own arithmetic)
- One 1920x1080 frame is 8.29 MB. At 144 Hz one pass over the frames is 1.19 GB/s, and one frame lasts 6.94 ms. The
  plain file adds one CPU copy per frame (a read and a write).
- Field evidence that it works at all: a B8-rc1 user and a contributor run it with a plain /dev/shm file on Fedora 45,
  the contributor on Wayland.
- Sources: own calculation , LG-issue 1363 (2026-12-11) , https://github.com/gnif/LookingGlass/pull/1362 (2026-12-08)
- Design: L-D5, L-D19.

---------------------------------------------------------------------------------------------------

## 6. The client on GNOME

**F6.1 On GNOME the window has a title bar only if the client was built with libdecor.** (high; run with libdecor)
- Mutter 51.0 does not offer server-side decorations. The client uses libdecor only when it was built with it and the
  compositor is `gnome-shell`; it logs `Selected  : libdecor`. Without it the documented way is Super + right click.
- Run on GNOME Shell 51.2: the window "Looking Glass (client)" opens within 0.3 to 0.5 seconds with 1024x768, a title
  bar and a close button, with both versions.
- Sources: https://gitlab.gnome.org/GNOME/mutter/-/blob/51.0/src/meson.build , LG7
  client/displayservers/Wayland/desktops/libdecor/libdecor.c (line 263) , LG8-doc faq/ , Trial B7 , Trial B8
- Design: build switch in the guide (section 8.2); the owner's own desktop is HL-1.

**F6.2 Upstream does not support GNOME officially.** (high)
- B7 FAQ: libdecor support "is not a priority feature and may break, please seek alternatives if you require stable
  operation". The maintainer on 2026-06-01: "we do not officially support gnome".
- In the trial no fault of the window appeared on GNOME Shell 51.2: maximising, full screen, minimising, another
  workspace and a monitor that was switched off, 10 seconds each while pictures arrived (B7).
- Sources: LG7-doc faq/ , LG-issue 1242 , Trial B7
- Design: two ways to the picture that do not need the client stay available (L-D2, section 8.3).

**F6.3 GNOME asks once whether the client may take over the keyboard shortcuts.** (high; run)
- The first ScrLk brings the dialog "Allow inhibiting shortcuts" with Deny and Allow. The answer is remembered only if the
  window matches an installed `.desktop` file. The next start of the client does not ask again.
- **The question ends the capture. After Allow ScrLk has to be pressed again** (both versions).
- After Deny ScrLk still captures the mouse, but the Windows key also opens GNOME's overview, and GNOME does not ask
  again.
- Super+Escape gives the shortcuts back at any time; the pointer stays captured.
- Documented repair, as a normal user; it worked in the trial:
  `flatpak permission-set gnome shortcuts-inhibitor looking-glass-client.desktop GRANTED`
- Sources: https://github.com/GNOME/gnome-shell/blob/51.0/js/ui/inhibitShortcutsDialog.js , LG8-doc troubleshooting/ ,
  Trial B7 , Trial B8
- Design: the clicks in the status and in the guide (sections 4.6 and 9); blueVM does not change the application id
  (L-D4).

**F6.4 The installed .desktop file matches the client's default window id.** (high; run)
- `looking-glass-client.desktop`: Name `Looking Glass Client`, `StartupWMClass=looking-glass-client`; the client's default
  `win:appId` is `looking-glass-client`. GNOME stored its answer (F6.3) under this name.
- Sources: LG7 resources/looking-glass-client.desktop.in , LG8 resources/looking-glass-client.desktop.in , Trial B7 ,
  Trial B8
- Design: L-D4 leaves `win:appId` alone.

**F6.5 The picture follows the monitor's rate, new frames follow Windows.** (high)
- The client draws at most once per refresh of the monitor (144 Hz). How many NEW pictures arrive depends on the refresh
  rate that Windows uses on its display.
- Sources: LG7 client/src/main.c , LG8 doc/performance.rst
- Design: Windows has to be set to 144 Hz (section 9); how it is measured (L-D19).

**F6.6 Nothing protects a running VM when the computer goes to sleep.** (the driver high; the consequences inferred)
- The driver vfio-pci has functions only for runtime power saving, none for the sleep of the whole computer, so it saves
  nothing of the card's state. Whether the card and Windows go on afterwards is open; one upstream user reports a guest
  that survived, with another kind of card (F1.14, #1363).
- GNOME's shipped settings darken the screen after 5 minutes and let the computer sleep after 15 minutes without input,
  on mains power too. A game controller is no input for GNOME, least of all one that belongs to the VM. On the reference
  PC both are switched off (`nothing` and 0), so only a sleep by hand matters there.
- `win:autoScreensaver` (off by default) keeps the screen on while a program in Windows asks for it.
- Sources: KN drivers/vfio/pci/vfio_pci_core.c (lines 581-585) , the GNOME schemas and `gsettings get` on the reference
  PC , LG7 client/src/config.c
- Design: a warning in the guide (section 9), a row in section 7.6, a risk (section 17) and HL-15.

---------------------------------------------------------------------------------------------------

## 7. The Windows side

**F7.1 Downloads, checksums and signature of the Windows program.** (high)
- B7: "Windows Host" in the Stable block of the download page, looking-glass-host-B7.zip, SHA-256
  `c2415a5a0c405f1d6aa936986bdd4b806c50574b4521747e113c3be2be047b1b`, with looking-glass-host-setup.exe.
- B8-rc1: "Windows IDD" in the block "Release Candidate", looking-glass-idd-B8-rc1.zip, SHA-256
  `65dd2c3d873b2a3cd7adf11d0e0f83ade18f7968711abbfb85a408d514ddb50f`, with looking-glass-idd-setup.exe. It installs a
  display driver, an input driver and a helper program, and on request the IVSHMEM driver.
- The installers are signed by HostFission, the legal entity in the footer of the official site. The programs never
  update themselves.
- Sources: https://looking-glass.io/artifact/B7/host , https://looking-glass.io/artifact/B8-rc1/idd , LG-dl , LG8
  doc/install_idd.rst , own SHA-256 calculation and signature inspection (2026-12-22)
- Design: sections 9 and 20.7.

**F7.2 The B7 installer.** (high)
- Run as administrator. Components, all on by default: "IVSHMEM Driver", "Looking Glass (host) Service", "Start Menu
  Shortcut". Log: `%ProgramData%\Looking Glass (host)\looking-glass-host.txt`.
- The service starts with Windows and also captures the sign-in screen, the lock screen and UAC prompts.
- Without a usable display the service gives up after five tries within about half a minute; then the service or Windows
  has to be restarted.
- Sources: LG7-doc install_host/ , LG7-doc faq/ , LG7 host/platform/Windows/installer.nsi ,
  LG7 host/platform/Windows/src/service.c (lines 562-690)
- Design: order of the steps in Windows: driver and display first, then Looking Glass, then a restart (section 9).

**F7.3 The IVSHMEM driver comes with the Looking Glass installer and is signed by Microsoft.** (high)
- It is not on the virtio-win ISO. It has a Microsoft attestation signature, so neither test signing nor a change of
  Secure Boot is needed. Older advice to turn Secure Boot off is obsolete.
- In Device Manager "PCI standard RAM Controller" becomes "IVSHMEM Device" under System devices.
- Sources: LG7-doc install_host/ , https://github.com/virtio-win/virtio-win-pkg-scripts , own inspection of the files ,
  https://learn.microsoft.com/en-us/windows-hardware/drivers/dashboard/driver-signing-offerings (2026-04-14)
- Design: the guide never touches Secure Boot, memory integrity or test signing (section 9).

**F7.4 Open point: the Windows Driver Policy.** (medium)
- Since April 2026 Windows 11 checks kernel drivers against a policy and later enforces it. Microsoft's pages do not say
  what happens to attestation-signed drivers in enforcement. Windows logs event 3076 (would be blocked) or 3077 (blocked)
  in CodeIntegrity/Operational.
- Sources: https://support.microsoft.com/en-us/windows/hardware/drivers/the-windows-driver-policy (2026-12-18)
- Design: the guide names the two events and tells the user to stop there, not to weaken the policy (section 9, HL-13).

**F7.5 Which display B7 shows.** (high)
- It ignores the emulated displays (Basic Render Driver, QXL, QEMU standard VGA) and takes the first output of a real
  graphics card that is part of the Windows desktop, whether it is the main display or not. Without one: `Failed to
  locate a valid output device`.
- Windows 11 shows the taskbar only on the main display by default (a vendor page and a community answer; no document of
  Microsoft was found).
- Sources: LG7 host/platform/Windows/capture/D12/d12.c (lines 925-1021) ,
  https://consumer.huawei.com/uk/support/content/en-gb15840371 (undated, read 2026-12-22) ,
  https://learn.microsoft.com/en-us/answers/questions/5534370 (2025-08-28)
- Design: before finalisation the emulated display stays the main one, so the picture of Looking Glass is an empty
  desktop, and that is right (section 9, section 5.4).

**F7.6 Not every dummy plug offers 144 Hz.** (medium)
- Example: one common HDMI plug lists 1920x1080 at 60, 100 and 120 Hz. A second cable from the real monitor to the NVIDIA
  card brings the monitor's own modes (inference; the refresh rate depends on that input).
- Sources: https://www.adafruit.com/product/4247 (read 2026-12-22)
- Design: O-L7.

**F7.7 Windows turns an idle display off, and then the picture stops.** (high)
- The documented fix is the Power Options of Windows.
- Sources: LG7-doc faq/
- Design: section 9.

**F7.8 Without an emulated display, screens before Windows are not visible.** (medium, derived)
- Both versions of the docs keep an emulated VGA display as a fallback, and B7 shows it by itself whenever Looking Glass
  sends no picture (F2.11). With `none` the client cannot show the firmware, the question of BitLocker, recovery or
  blue-screen pictures, nor a Windows without Looking Glass. The sign-in screen is visible (F7.2).
- The price of keeping it: Windows then has a second display, which the user has to switch off in Windows ("Show only
  on ..."), or windows and the pointer can end up there.
- Sources: LG7-doc install_libvirt/ , LG8-doc install_libvirt/ , LG7 client/src/app.c (lines 1072-1110)
- Design: Restore Setup Display stays the way back (section 8.3); the messages for a finalised VM (section 4.7); the
  choice belongs to the owner (O-L10).

**F7.9 B8's Windows part needs two settings by hand.** (high, read; nobody here tried it)
- **The refresh rate.** The IDD uses 60 Hz until the user adds 1920x1080 at the exact rate of the monitor: icon "Looking
  Glass (IDD)" in the notification area, "Open configuration", `<add new>`, "Update", "prefer", "Save & reload driver".
- **"Make LG the only monitor"** is on by default. It makes the display of Looking Glass the only active one of Windows
  and keeps it so. Any other display, also the emulated one, then shows no Windows. Switching the setting off does not
  bring back a display that Windows has already switched off.
- Resolutions that do not fit into the shared memory are left out at the start, so a picture is never cut.
- Sources: LG8 doc/idd_configuration.rst , LG8 idd/LGIddHelper/CRegistrySettings.cpp (line 258, `ExclusiveMonitor` with
  the default true) , LG8-doc performance/
- Design: section 20.7.

**F7.10 What the overlay can measure.** (high; the keys run with B7)
- ScrLk+D shows `FPS` (pictures drawn) and `UPS` (new pictures from Windows), refreshed every half second. ScrLk+T shows
  graphs with minimum, maximum and average in milliseconds; in B7 the last 256 samples, about 1.8 seconds at 144 Hz.
- The graphs of ScrLk+T cover the numbers of ScrLk+D (run).
- Nothing is written to a file, so results are screenshots or notes. A still desktop delivers no new pictures.
- No overlay measures the time from a key press to the picture.
- Sources: LG7-doc usage/ , LG7 client/src/overlay/fps.c , LG7 client/src/overlay/graphs.c , LG8-doc performance/ ,
  Trial B7
- Design: the measuring method (L-D19).

**F7.11 Processor cores for Linux.** (high)
- The docs ask for at least two cores for the host: "if you have a 6 core CPU, only assign 4 cores (8 threads) to the
  guest". blueVM's default plan for this CPU gives the VM five cores and keeps one.
- Sources: LG7-doc install_libvirt/ (Additional tuning) , LG7-doc requirements/ , virtinst/bluevm/plan.py (repository)
- Design: not part of the acceptance, because blueVM cannot change the cores of an existing VM; something to try before
  the kernel module (section 18).

**F7.12 Windows may warn about the installer.** (medium)
- SmartScreen can warn about a file with a normal certificate until it has enough reputation, and then names the
  publisher.
- Sources: https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation (2026-05-06)
- Design: the guide says that the publisher must read HostFission (section 9).

---------------------------------------------------------------------------------------------------

## 8. The reference PC and blueVM's own code

**F8.1 Installed versions.** (high)
- kernel 7.2.11-300, libvirt 12.6.0-2, qemu-kvm 11.1.2-1, spice-server 0.16.0-9, systemd 262-3, selinux-policy 45.23-1
  (enforcing; `virtqemud_t` permissive), dracut 111-4, gnome-shell and mutter 51.0-1, libdecor 0.2.5-3, nettle 4.0-5.
- Not installed: a Looking Glass client, gcc, cmake, any development package. No AppIndicator library or GNOME extension
  either, so virt-manager's tray icon cannot be shown there, and the program ends with its last window
  (virtManager/systray.py, virtManager/engine.py).
- bubblewrap 0.12.0-1 and fuse3 3.18.3-1 are installed, Mesa has the version 26.2.3-1. The font package
  dejavu-sans-mono-fonts is not installed.
- `/usr/local` is part of the root file system, `root:root` 0755. `/dev/shm` is a tmpfs, mode 1777, without a
  `looking-glass` file. `/` and `/home` lie on the same btrfs file system, so a file in the home folder that grows without
  end also takes the space of Fedora and of the VM's disk.
- Sources: rpm, `ls -Z`, /proc/self/mountinfo on the reference PC
- Design: sections 6 and 8; the size limit of the log (section 4.6); how long opening automatically works (section 7.5).

**F8.2 virt-manager changes its own environment.** (high)
- `virtManager/virtmanager.py` sets `GSETTINGS_SCHEMA_DIR` and `SSH_ASKPASS_REQUIRE`; a child process would inherit both.
- Sources: virtManager/virtmanager.py (lines 215-221, repository, commit 94adce003)
- Design: `client_environ()` removes them (L-D14).

**F8.3 There is a place for a per-VM switch.** (high)
- The relocatable settings schema `org.virt-manager.virt-manager.vm` holds the per-VM settings; `config.get_pervm()`,
  `set_pervm()` and `listen_pervm()` work with any key of it. A new key means one more block in
  `data/org.virt-manager.virt-manager.gschema.xml`. Using a key that is not in the installed schema ends the program.
- Sources: virtManager/config.py (`get_pervm`) , data/org.virt-manager.virt-manager.gschema.xml (repository)
- Design: the switch for opening automatically (L-D12).

**F8.4 Only single USB devices can go to a VM on this PC.** (high)
- The CPU's USB controllers share an IOMMU group with the integrated GPU, and the chipset's controller shares one with
  the disks and the network card. Whole controllers therefore stay on the host.
- Sources: docs/rancangan/FASE4-BLUEVM-HOST.md (section 14) , docs/PROGRESS.md (repository)
- Design: L-D16.

**F8.5 An installed blueVM has no docs folder.** (high)
- The package ships only README.md and NEWS.md as documentation. A file named in a `%doc` line of `%files common` is
  installed in `/usr/share/doc/virt-manager-common/`, as Fedora's own package shows on the reference PC.
- Sources: virt-manager.spec.in (repository, commit 94adce003) , `ls /usr/share/doc/virt-manager-common` on the
  reference PC
- Design: messages show the path of the guide that exists (section 4.1); one line in the spec file (section 13.2).

---------------------------------------------------------------------------------------------------

## Open questions (need the reference hardware or an owner decision)

1. Do the build and the window of B7 also work on the owner's own computer, with GNOME Shell 51.0 and the driver of the
   integrated GPU? In containers both worked (F1.11, F6.1).
2. Do the two tmpfiles.d lines give the right owner, mode and label on the reference PC too, as they did in a VM as root and
   at boot (F4.8), and does a VM start with that file without an SELinux denial?
3. Is the plain file fast enough at 1920x1080 and 144 Hz on the Ryzen 5 5500GT (F5.4, F5.5)? This decides whether kvmfr is
   ever worth its price (F5.2, F5.3).
4. Which refresh rates does Windows offer on the second input of the real monitor, and does Windows keep that display when
   the monitor shows Fedora (F7.6)?
5. Which log lines appear with the real program in Windows, at its start, a Windows shutdown, a Windows restart and a
   forced stop? The trial showed them with Looking Glass's program for Linux, with test senders and with a QEMU without
   Windows (F2.6, F2.7, F2.12, F2.13). And how often does the program in Windows answer without sending a picture
   (F2.6)?
6. What does virt-manager's console show for a VM without an emulated display (F3.5)?
7. Does Windows load the IVSHMEM driver once the driver policy is enforced (F7.4)?
8. When does a stable B8 appear? It would remove the need for a plug, the build problem of B7 and its open faults (F1.1,
   F1.3, F1.9, F1.15).
9. Can the faults of F1.15 be used for a real attack, and which rights does a program in Windows need for it?
10. Does the mouse still work in the console window after the guest tools, after the NVIDIA driver and after the second
    display (F3.10)?
11. Which inputs does the owner's monitor have, and which refresh rate does each one take (F7.6)?
12. Does Windows load B8's drivers with Secure Boot and memory integrity on, does "Make LG the only monitor" behave as
    documented (F7.9), and does QEMU's own file get pictures with B8 (F4.3)?
