# blueVM: privileged entry point, polkit actions and runtime directories of bluevm-host.
# The policy is English only: xgettext has no polkit ITS rules in the build environment.
configure_file(
  input: 'bluevm-host.in',
  output: 'bluevm-host',
  configuration: {'PYTHON': python3.full_path(), 'PKGDIR': pkgdir},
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
  install_mode: 'rw-r--r--',
)

install_data(
  'bluevm.tmpfiles.conf',
  rename: 'bluevm.conf',
  install_dir: prefix / 'lib' / 'tmpfiles.d',
  install_mode: 'rw-r--r--',
)
