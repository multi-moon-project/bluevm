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
  install_mode: 'rw-r--r--',
)

install_data(
  'bluevm.tmpfiles.conf',
  rename: 'bluevm.conf',
  install_dir: prefix / 'lib' / 'tmpfiles.d',
  install_mode: 'rw-r--r--',
)
