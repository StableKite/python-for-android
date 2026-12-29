import glob
import sh
import subprocess
import os
import stat
from hashlib import sha256
from threading import Lock

from os import environ, utime
from os.path import commonpath, dirname, exists, join, isfile, realpath
import shutil

from packaging.version import Version
from pythonforandroid.logger import info, shprint, warning
from pythonforandroid.python_source import CPYTHON_SHA256, CPYTHON_URL, CPYTHON_VERSION
from pythonforandroid.recipe import Recipe, TargetPythonRecipe
from pythonforandroid.util import (
    current_directory,
    ensure_dir,
    walk_valid_filens,
    BuildInterruptingException,
)

NDK_API_LOWER_THAN_SUPPORTED_MESSAGE = (
    'Target ndk-api is {ndk_api}, '
    'but the python3 recipe supports only {min_ndk_api}+'
)


class Python3Recipe(TargetPythonRecipe):
    '''
    The python3's recipe
    ^^^^^^^^^^^^^^^^^^^^

    The python 3 recipe can be built with some extra python modules, but to do
    so, we need some libraries. By default, we ship the python3 recipe with
    some common libraries, defined in ``depends``. We also support some optional
    libraries, which are less common that the ones defined in ``depends``, so
    we added them as optional dependencies (``opt_depends``).

    Below you have a relationship between the python modules and the recipe
    libraries::

        - _ctypes: you must add the recipe for ``libffi``.
        - _sqlite3: you must add the recipe for ``sqlite3``.
        - _ssl: you must add the recipe for ``openssl``.
        - _bz2: you must add the recipe for ``libbz2`` (optional).
        - _lzma: you must add the recipe for ``liblzma`` (optional).

    .. note:: This recipe can be built only against API 21+.

    .. versionchanged:: 2019.10.06.post0
        - Refactored from deleted class ``python.GuestPythonRecipe`` into here
        - Added optional dependencies: :mod:`~pythonforandroid.recipes.libbz2`
          and :mod:`~pythonforandroid.recipes.liblzma`

    .. versionchanged:: 0.6.0
        Refactored into class
        :class:`~pythonforandroid.python.GuestPythonRecipe`
    '''

    version = CPYTHON_VERSION
    url = CPYTHON_URL
    sha256sum = CPYTHON_SHA256
    name = 'python3'

    patches = [
        'patches/pyconfig_detection.patch',
        'patches/reproducible-buildinfo.diff',
    ]

    depends = ['hostpython3', 'sqlite3', 'openssl', 'libffi']
    # those optional depends allow us to build python compression modules:
    #   - _bz2.so
    #   - _lzma.so
    opt_depends = ['libbz2', 'liblzma']
    '''The optional libraries which we would like to get our python linked'''

    configure_args = [
        '--host={android_host}',
        '--build={android_build}',
        '--enable-ipv6',
        '--enable-loadable-sqlite-extensions',
        '--enable-shared',

        # Attempt on making the builds lighter
        '--disable-test-modules',
        '--without-doc-strings',
        '--without-ensurepip',
        '--without-readline',
        '--without-static-libpython',

        # Android prefix
        '--prefix={prefix}',

        # Special cross compile args
        'ac_cv_file__dev_ptc=no',
        'ac_cv_file__dev_ptmx=yes',
        'ac_cv_header_bzlib_h=no',
        'ac_cv_header_sys_eventfd_h=no',
        'py_cv_module__curses=n/a',
        'py_cv_module__curses_panel=n/a',
        'py_cv_module__tkinter=n/a'
    ]

    '''The configure arguments needed to build the python recipe. Those are
    used in method :meth:`build_arch` (if not overwritten like python3's
    recipe does).
    '''

    MIN_NDK_API = 21
    '''Sets the minimal ndk api number needed to use the recipe.

    .. warning:: This recipe can be built only against API 21+, so it means
        that any class which inherits from class:`GuestPythonRecipe` will have
        this limitation.
    '''

    stdlib_dir_blacklist = {
        '__pycache__',
        'curses',
        'ensurepip',
        'idlelib',
        'lib2to3',
        'pydoc_data',
        'test',
        'tests',
        'tkinter',
        'turtledemo',
        'venv'
    }
    '''The directories that we want to omit for our python bundle'''

    stdlib_filen_blacklist = [
        '*.exe',
        '*.py',
        '*.whl',
        'turtle.pyc'
    ]
    '''The file extensions that we want to blacklist for our python bundle'''

    site_packages_dir_blacklist = {
        '__pycache__',
        'tests'
    }
    '''The directories from site packages dir that we don't want to be included
    in our python bundle.'''

    site_packages_excluded_dir_exceptions = [
        # 'numpy' is excluded here because importing with `import numpy as np`
        # can fail if the `tests` directory inside the numpy package is excluded.
        'numpy',
    ]
    '''Directories from `site_packages_dir_blacklist` will not be excluded
    if the full path contains any of these exceptions.'''

    site_packages_filen_blacklist = [
        '*.py',
        '*.pyx'
    ]
    '''The file extensions from site packages dir that we don't want to be
    included in our python bundle.'''

    compiled_extension = '.pyc'
    '''the default extension for compiled python files.

    .. note:: the default extension for compiled python files has been .pyo for
        python 2.x-3.4 but as of Python 3.5, the .pyo filename extension is no
        longer used and has been removed in favour of extension .pyc
    '''

    disable_gil = True
    '''Enable CPython 3.15 free-threading (no GIL) on the Android target.'''

    built_libraries = {"libpythonbin.so": "./android-build/"}

    def __init__(self, *args, **kwargs):
        self._ctx = None
        self._cp315_patch_lock = Lock()
        super().__init__(*args, **kwargs)

    def __getstate__(self):
        lock = self._cp315_patch_lock
        if lock.locked() or getattr(self, "_cp315_verified_batch", None) is not None:
            raise BuildInterruptingException(
                'Active CPython 3.15 patch batch cannot be serialized'
            )
        state = self.__dict__.copy()
        state.pop("_cp315_patch_lock", None)
        return state

    def __setstate__(self, state):
        if state.get("_cp315_verified_batch") is not None:
            raise BuildInterruptingException(
                'Unsafe serialized CPython 3.15 batch state'
            )
        self.__dict__.update(state)
        self._cp315_patch_lock = Lock()

    @property
    def _libpython(self):
        '''return the python's library name (with extension)'''
        return 'libpython{link_version}.so'.format(
            link_version=self.link_version
        )

    @property
    def link_version(self):
        '''return the python's library link version e.g. 3.7m, 3.8'''
        major, minor = self.major_minor_version_string.split('.')
        flags = ''
        if major == '3' and int(minor) < 8:
            flags += 'm'
        if major == '3' and int(minor) >= 13 and self.disable_gil:
            flags += 't'
        return '{major}.{minor}{flags}'.format(
            major=major,
            minor=minor,
            flags=flags
        )

    def apply_patches(self, arch, build_dir=None):
        # CPython 3.15 source admission must be exclusive across DIFFERENT
        # recipe instances AND separate p4a processes using the same tree.
        # The instance mutex alone cannot protect a shared source directory.
        version = Version(self.version)
        if version.major == 3 and version.minor == 15:
            if not self._cp315_patch_lock.acquire(blocking=False):
                raise BuildInterruptingException(
                    'Concurrent CPython 3.15 patch batch refused'
                )
            try:
                # p4a's original is_patched() always reads the canonical root.
                # Reject an alternative directory before even creating a lock.
                source_dir = realpath(self.get_build_dir(arch.arch))
                if (build_dir is not None and realpath(build_dir) != source_dir):
                    raise BuildInterruptingException(
                        'CPython 3.15 noncanonical build_dir changes .patched semantics'
                    )
                if not os.path.isdir(source_dir):
                    raise BuildInterruptingException(
                        'CPython 3.15 source tree missing before patch admission'
                    )
                # Lock is intentionally in the build-root PARENT, not in the
                # authenticated CPython source files, and is NEVER unlinked:
                # unlinking would permit different processes to lock new inodes.
                lock_path = join(dirname(source_dir),
                                 '.' + os.path.basename(source_dir) +
                                 '.stablekite-cp315t-patches.lock')
                try:
                    import fcntl  # p4a CP315t build host must support POSIX flock
                    flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
                    fd = os.open(lock_path, flags, 0o600)
                except (ImportError, AttributeError, OSError) as exc:
                    raise BuildInterruptingException(
                        'CPython 3.15 shared source lock unavailable'
                    ) from exc
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        raise BuildInterruptingException(
                            'CPython 3.15 shared source lock is not a regular file'
                        )
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError as exc:
                        raise BuildInterruptingException(
                            'Concurrent CPython 3.15 shared source batch refused'
                        ) from exc
                    return self._apply_patches_with_original_dispatch(arch, build_dir)
                finally:
                    # Closing the descriptor also releases the kernel lock on
                    # normal return, exception, or terminated build process.
                    os.close(fd)
            finally:
                self._cp315_patch_lock.release()
        return self._apply_patches_with_original_dispatch(arch, build_dir)

    def _apply_patches_with_original_dispatch(self, arch, build_dir=None):

        _p_version = Version(self.version)
        if _p_version.major == 3 and _p_version.minor == 7:
            self.patches += [
                'patches/py3.7.1_fix-ctypes-util-find-library.patch',
                'patches/py3.7.1_fix-zlib-version.patch',
            ]

        if 8 <= _p_version.minor <= 10:
            self.patches.append('patches/py3.8.1.patch')

        # Keep older versions on their original patches; v3.15 has different
        # surrounding source context and must not rely on GNU patch fuzz.
        if _p_version.major == 3 and _p_version.minor == 15:
            replacements = {
                'patches/pyconfig_detection.patch': 'patches/cpython315_pyconfig_detection.patch',
                'patches/reproducible-buildinfo.diff': 'patches/cpython315_reproducible-buildinfo.diff',
            }
            self.patches = [replacements.get(p, p) for p in self.patches]

        if _p_version.minor >= 11:
            if _p_version.minor == 15:
                self.patches.append('patches/cpython315_ctypes-find-library.patch')
            else:
                self.patches.append('patches/cpython-311-ctypes-find-library.patch')

        if _p_version.minor == 14:
            self.patches.append('patches/3.14_armv7l_fix.patch')
            self.patches.append('patches/3.14_fix_remote_debug.patch')

        if shutil.which('lld') is not None:
            if _p_version.minor == 7:
                self.patches.append("patches/py3.7.1_fix_cortex_a8.patch")
            elif _p_version.minor == 15:
                self.patches.append("patches/cpython315_fix_cortex_a8.patch")
            elif _p_version.minor >= 8:
                self.patches.append("patches/py3.8.1_fix_cortex_a8.patch")

        self.patches = list(dict.fromkeys(self.patches))  # preserve order for reproducibility
        if _p_version.major == 3 and _p_version.minor == 15:
            # A standalone apply_patch() must never bypass the full-source
            # and patch-asset SHA256 checks performed by this batch entry.
            if getattr(self, '_cp315_verified_batch', None) is not None:
                raise BuildInterruptingException(
                    'Reentrant CPython 3.15 patch batch refused'
                )
            self._verify_cp315_exact_patch_inputs(arch, build_dir)
            batch_dir = realpath(
                build_dir if build_dir is not None else self.get_build_dir(arch.arch)
            )
            already_patched = isfile(join(batch_dir, '.patched'))
            self._cp315_verified_batch = {
                'arch': arch.arch,
                'dir': batch_dir,
                'sequence': tuple(self.patches),
                'next': 0,
            }
            try:
                # This is the ORIGINAL pinned Recipe.apply_patches dispatcher.
                # The only admitted call path to our CP315 apply_patch is
                # through its verified patch batch.
                super().apply_patches(arch, build_dir)
                if (not already_patched and
                        self._cp315_verified_batch['next'] != len(self.patches)):
                    raise BuildInterruptingException(
                        'Incomplete CPython 3.15 patch batch; marker unsafe'
                    )
            finally:
                self._cp315_verified_batch = None
            return
        super().apply_patches(arch, build_dir)

    def _verify_cp315_exact_patch_inputs(self, arch, build_dir=None):
        """Fail closed on source drift before any 3.15 GNU patch mutates files.

        Guard the four complete CPython v3.15.2 patch targets, including
        the optional armv7 linker patch target even when lld is absent.
        A preexisting .patched marker requires exact admitted postimages.
        This is NOT verification of the entire CPython source Git tree.
        """
        if self.version != CPYTHON_VERSION:
            raise BuildInterruptingException(
                f'Pinned CPython patch guard requires exactly version {CPYTHON_VERSION}'
            )
        expected_patches = [
            'patches/cpython315_pyconfig_detection.patch',
            'patches/cpython315_reproducible-buildinfo.diff',
            'patches/cpython315_ctypes-find-library.patch',
        ]
        if 'patches/cpython315_fix_cortex_a8.patch' in self.patches:
            expected_patches.append('patches/cpython315_fix_cortex_a8.patch')
        if self.patches != expected_patches:
            raise BuildInterruptingException(
                'Unexpected CPython 3.15 patch sequence; source verification aborted'
            )
        # Whole-file source digests do not validate the actual patch payload:
        # pin all four patch assets even if lld is absent on this host.
        self._verify_cp315_patch_assets()

        before = {
            'Lib/site.py': '687f54712e5df424dccdb399cd2b73be88507797801db7ee38f17dd79de62666',
            'Makefile.pre.in': '918d2a0cbc564ed4e3f72a3bf7b1afa41c570b2a328fc0095f14fe9573433ea9',
            'Lib/ctypes/util.py': '7b7ff6764958eb2657abfd3befd1eb2a9d7ad9feacc25d96d2c2e2767f9528ab',
            'configure': '39f2b57e573ab4e759ad4ccd87bf2e1287c29c8af1385684dec915cbd9530591',
        }
        after = {
            'Lib/site.py': '5b9989c059fdb6d2780d0dc107d0112bb4a5669d8ee69c55a4cdb184dc9f2a6e',
            'Makefile.pre.in': '299b01eff7507d660ff08e45bc05368755f67f9da966f743f02364b945b6156a',
            'Lib/ctypes/util.py': '78c51ddf3cd00818746df74512294c9d2f9d91f27b1180b42085d7a8ddd23665',
            'configure': '27e1d7b992f55d632dc2be3aa181f5faad1249bd78772d0ca0b332f1a27d6a01',
        }
        source_dir = build_dir if build_dir is not None else self.get_build_dir(arch.arch)
        root = realpath(source_dir)
        # P4A's Recipe.is_patched(arch) checks get_build_dir(arch.arch),
        # even if Recipe.apply_patches receives an explicit build_dir.
        # Reject that ambiguous marker/destination combination for CP315t.
        if root != realpath(self.get_build_dir(arch.arch)):
            raise BuildInterruptingException(
                'CPython 3.15 noncanonical build_dir changes .patched semantics'
            )
        patched = isfile(join(root, '.patched'))
        expected = dict(after) if patched else dict(before)
        if 'patches/cpython315_fix_cortex_a8.patch' not in expected_patches:
            expected['configure'] = before['configure']

        for relpath, digest in expected.items():
            target = realpath(join(root, relpath))
            if commonpath((root, target)) != root:
                raise BuildInterruptingException(
                    f'Unsafe CPython 3.15 target outside build tree: {relpath}'
                )
            try:
                with open(target, 'rb') as source_file:
                    actual = sha256(source_file.read()).hexdigest()
            except OSError as exc:
                raise BuildInterruptingException(
                    f'Missing/unreadable pinned CPython 3.15 source: {relpath}: {exc}'
                ) from exc
            if actual != digest:
                raise BuildInterruptingException(
                    f'CPython 3.15 source SHA256 mismatch ({relpath}); '
                    f'expected {digest}, got {actual}; no patches applied'
                )

    def _verify_cp315_patch_assets(self, selected=None):
        """Check exact GNU patch bytes before use, not just patch filenames."""
        permitted = {
            'patches/cpython315_pyconfig_detection.patch': '540a9f22e2a99a7d3680c70c05aaf96b197836e9bfc849e56791d089a92c3124',
            'patches/cpython315_reproducible-buildinfo.diff': '02d71456766f8d7b9e4b586c48f17904d7705db4f53066d9eea78ffb030f9035',
            'patches/cpython315_ctypes-find-library.patch': '8ca65011bf727f3d7e47929ae8f86451c90b5b7cce52036e1052a871088fd496',
            'patches/cpython315_fix_cortex_a8.patch': '1aa87e99d6debbc4e377aedad9cd75f3f6da57b04f382f65094fc256544b2ff9',
        }
        if selected is not None and selected not in permitted:
            raise BuildInterruptingException(
                f'Unexpected CPython 3.15 patch asset: {selected}'
            )
        recipe_root = realpath(self.get_recipe_dir())
        for relpath, expected in permitted.items():
            if selected is not None and relpath != selected:
                continue
            absolute_path = realpath(join(recipe_root, relpath))
            if commonpath((recipe_root, absolute_path)) != recipe_root:
                raise BuildInterruptingException(
                    f'Unsafe CPython 3.15 patch asset outside recipe dir: {relpath}'
                )
            try:
                with open(absolute_path, 'rb') as patch_file:
                    actual = sha256(patch_file.read()).hexdigest()
            except OSError as exc:
                raise BuildInterruptingException(
                    f'Missing/unreadable CPython 3.15 patch asset: {relpath}: {exc}'
                ) from exc
            if actual != expected:
                raise BuildInterruptingException(
                    f'CPython 3.15 patch SHA256 mismatch ({relpath}); '
                    f'expected {expected}, got {actual}; no GNU patch applied'
                )

    def apply_patch(self, filename, arch, build_dir=None):
        # GNU patch -t alone can silently reverse an already applied patch.
        # The exact 3.15 target patch series must fail closed on both changed
        # source context and accidental reapplication.
        _p_version = Version(self.version)
        if _p_version.major == 3 and _p_version.minor == 15:
            allowed = {
                'patches/cpython315_pyconfig_detection.patch',
                'patches/cpython315_reproducible-buildinfo.diff',
                'patches/cpython315_ctypes-find-library.patch',
                'patches/cpython315_fix_cortex_a8.patch',
            }
            if filename not in allowed:
                raise BuildInterruptingException(
                    f'Unexpected CPython 3.15 source patch: {filename}'
                )
            # Even with a pinned patch filename, calling this method alone
            # used to omit the complete preimage SHA256 check. Fail closed
            # unless the original base Recipe dispatcher entered it through
            # the verified, ordered apply_patches() batch above.
            batch = getattr(self, '_cp315_verified_batch', None)
            if batch is None:
                raise BuildInterruptingException(
                    'CPython 3.15 patch requires verified apply_patches batch'
                )
            source_dir = build_dir if build_dir is not None else self.get_build_dir(arch)
            if (arch != batch['arch'] or realpath(source_dir) != batch['dir'] or
                    batch['next'] >= len(batch['sequence']) or
                    filename != batch['sequence'][batch['next']]):
                raise BuildInterruptingException(
                    'CPython 3.15 patch order, architecture or source dir drift'
                )
            # Recheck the actual patch-asset bytes immediately before GNU.
            self._verify_cp315_patch_assets(filename)
            info(f'Applying strict CPython 3.15 source patch {filename}')
            shprint(
                sh.patch, '-t', '--forward', '-F0', '-d', source_dir,
                '-p1', '-i', join(self.get_recipe_dir(), filename), _tail=10,
            )
            batch['next'] += 1
            return
        super().apply_patch(filename, arch, build_dir=build_dir)

    def include_root(self, arch_name):
        return join(
            self.get_build_dir(arch_name), 'android-build', 'android-root',
            'include', f'python{self.link_version}'
        )

    def link_root(self, arch_name):
        return join(self.get_build_dir(arch_name), 'android-build')

    def get_python_root(self, arch):
        return join(self.get_build_dir(arch.arch), 'android-build', 'android-root')

    def get_android_python_exe(self, arch):
        return join(self.get_python_root(arch), 'bin', self.name)

    def should_build(self, arch):
        return not isfile(join(self.link_root(arch.arch), self._libpython))

    def prebuild_arch(self, arch):
        super().prebuild_arch(arch)
        self.ctx.python_recipe = self

    def get_recipe_env(self, arch=None, with_flags_in_cc=True):
        env = super().get_recipe_env(arch)
        env['HOSTARCH'] = arch.command_prefix
        env['CC'] = arch.get_clang_exe(with_target=True)
        env['PATH'] = '{hostpython_dir}:{old_path}'.format(
            hostpython_dir=self.get_recipe(
                'host' + self.name, self.ctx
            ).get_path_to_python(),
            old_path=env['PATH']
        )
        env['CFLAGS'] = ' '.join(
            [
                '-ffunction-sections',
                '-fdata-sections',
                '-fPIC'
            ]
        )

        env['LDFLAGS'] = env.get('LDFLAGS', '')
        if shutil.which('lld') is not None:
            # Note: The -L. is to fix a bug in python 3.7.
            # https://bugs.freebsd.org/bugzilla/show_bug.cgi?id=234409
            env['LDFLAGS'] += ' -L. -fuse-ld=lld'
        else:
            warning('lld not found, linking without it. '
                    'Consider installing lld if linker errors occur.')

        return env

    def set_libs_flags(self, env, arch):
        '''Takes care to properly link libraries with python depending on our
        requirements and the attribute :attr:`opt_depends`.
        '''
        def add_flags(include_flags, link_dirs, link_libs):
            env['CPPFLAGS'] = env.get('CPPFLAGS', '') + include_flags
            env['LDFLAGS'] = env.get('LDFLAGS', '') + link_dirs
            env['LIBS'] = env.get('LIBS', '') + link_libs

        info('Activating flags for sqlite3')
        recipe = Recipe.get_recipe('sqlite3', self.ctx)
        add_flags(' -I' + recipe.get_build_dir(arch.arch),
                  ' -L' + recipe.get_build_dir(arch.arch), ' -lsqlite3')

        info('Activating flags for libffi')
        recipe = Recipe.get_recipe('libffi', self.ctx)
        # In order to force the correct linkage for our libffi library, we
        # set the following variable to point where is our libffi.pc file,
        # because the python build system uses pkg-config to configure it.
        env['PKG_CONFIG_LIBDIR'] = recipe.get_build_dir(arch.arch)
        add_flags(' -I' + ' -I'.join(recipe.get_include_dirs(arch)),
                  ' -L' + join(recipe.get_build_dir(arch.arch), '.libs'),
                  ' -lffi')

        info('Activating flags for openssl')
        recipe = Recipe.get_recipe('openssl', self.ctx)
        self.configure_args.append('--with-openssl=' + recipe.get_build_dir(arch.arch))
        add_flags(recipe.include_flags(arch),
                  recipe.link_dirs_flags(arch), recipe.link_libs_flags())

        for library_name in {'libbz2', 'liblzma'}:
            if library_name in self.ctx.recipe_build_order:
                info(f'Activating flags for {library_name}')
                recipe = Recipe.get_recipe(library_name, self.ctx)
                add_flags(recipe.get_library_includes(arch),
                          recipe.get_library_ldflags(arch),
                          recipe.get_library_libs_flag())

        # python build system contains hardcoded zlib version which prevents
        # the build of zlib module, here we search for android's zlib version
        # and sets the right flags, so python can be build with android's zlib
        info("Activating flags for android's zlib")
        zlib_lib_path = arch.ndk_lib_dir_versioned
        zlib_includes = self.ctx.ndk.sysroot_include_dir
        zlib_h = join(zlib_includes, 'zlib.h')
        try:
            with open(zlib_h) as fileh:
                zlib_data = fileh.read()
        except IOError:
            raise BuildInterruptingException(
                "Could not determine android's zlib version, no zlib.h ({}) in"
                " the NDK dir includes".format(zlib_h)
            )
        for line in zlib_data.split('\n'):
            if line.startswith('#define ZLIB_VERSION '):
                break
        else:
            raise BuildInterruptingException(
                'Could not parse zlib.h...so we cannot find zlib version,'
                'required by python build,'
            )
        env['ZLIB_VERSION'] = line.replace('#define ZLIB_VERSION ', '')
        add_flags(' -I' + zlib_includes, ' -L' + zlib_lib_path, ' -lz')

        _p_version = Version(self.version)
        if _p_version.minor >= 11:
            self.configure_args.append('--with-build-python={python_host_bin}')

        if _p_version.minor >= 13 and self.disable_gil:
            self.configure_args.append("--disable-gil")

        self.configure_args = list(dict.fromkeys(self.configure_args))  # preserve order for reproducibility

        return env

    def build_arch(self, arch):
        if self.ctx.ndk_api < self.MIN_NDK_API:
            raise BuildInterruptingException(
                NDK_API_LOWER_THAN_SUPPORTED_MESSAGE.format(
                    ndk_api=self.ctx.ndk_api, min_ndk_api=self.MIN_NDK_API
                ),
            )

        recipe_build_dir = self.get_build_dir(arch.arch)

        # Create a subdirectory to actually perform the build
        build_dir = join(recipe_build_dir, 'android-build')
        ensure_dir(build_dir)

        sys_prefix = join(build_dir, "android-root")
        ensure_dir(sys_prefix)

        env = self.get_recipe_env(arch)
        env = self.set_libs_flags(env, arch)

        android_build = sh.Command(
            join(recipe_build_dir,
                 'config.guess'))().strip()

        with current_directory(build_dir):
            if not exists('config.status'):
                shprint(
                    sh.Command(join(recipe_build_dir, 'configure')),
                    *(' '.join(self.configure_args).format(
                                    android_host=env['HOSTARCH'],
                                    android_build=android_build,
                                    python_host_bin=self.get_recipe(
                                        'host' + self.name, self.ctx
                                    ).python_exe,
                                    prefix=sys_prefix).split(' ')),
                    _env=env)

            shprint(
                sh.make,
                'all',
                'INSTSONAME={lib_name}'.format(lib_name=self._libpython),
                _env=env
            )
            shprint(sh.make, 'install', _env=env)

            # rename executable
            if isfile("python"):
                sh.cp('python', 'libpythonbin.so')
            elif isfile("python.exe"):  # for macos
                sh.cp('python.exe', 'libpythonbin.so')

            # TODO: Look into passing the path to pyconfig.h in a
            # better way, although this is probably acceptable
            sh.cp('pyconfig.h', join(recipe_build_dir, 'Include'))

    def compile_python_files(self, dir):
        '''
        Compile the python files (recursively) for the python files inside
        a given folder.

        .. note:: python2 compiles the files into extension .pyo, but in
            python3, and as of Python 3.5, the .pyo filename extension is no
            longer used...uses .pyc (https://www.python.org/dev/peps/pep-0488)
        '''
        args = [self.ctx.hostpython]
        args += ['-OO', '-m', 'compileall', '-b', '-f', '-q', dir]
        subprocess.call(args)

    def create_python_bundle(self, dirn, arch):
        """
        Create a packaged python bundle in the target directory, by
        copying all the modules and standard library to the right
        place.
        """
        modules_build_dir = glob.glob(join(
            self.get_build_dir(arch.arch),
            'android-build',
            'build',
            'lib.*'
        ))[0]
        # Compile to *.pyc the python modules
        self.compile_python_files(modules_build_dir)
        # Compile to *.pyc the standard python library
        self.compile_python_files(join(self.get_build_dir(arch.arch), 'Lib'))
        # Compile to *.pyc the other python packages (site-packages)
        self.compile_python_files(self.ctx.get_python_install_dir(arch.arch))

        # Bundle compiled python modules to a folder
        modules_dir = join(dirn, 'modules')
        c_ext = self.compiled_extension
        ensure_dir(modules_dir)
        module_filens = (glob.glob(join(modules_build_dir, '*.so')) +
                         glob.glob(join(modules_build_dir, '*' + c_ext)))
        info("Copy {} files into the bundle".format(len(module_filens)))
        for filen in module_filens:
            info(" - copy {}".format(filen))
            shutil.copy2(filen, modules_dir)

        # zip up the standard library
        stdlib_zip = join(dirn, 'stdlib.zip')
        with current_directory(join(self.get_build_dir(arch.arch), 'Lib')):
            stdlib_filens = list(walk_valid_filens(
                '.', self.stdlib_dir_blacklist, self.stdlib_filen_blacklist))
            if 'SOURCE_DATE_EPOCH' in environ:
                # for reproducible builds
                stdlib_filens.sort()
                timestamp = int(environ['SOURCE_DATE_EPOCH'])
                for filen in stdlib_filens:
                    utime(filen, (timestamp, timestamp))
            info("Zip {} files into the bundle".format(len(stdlib_filens)))
            shprint(sh.zip, '-X', stdlib_zip, *stdlib_filens)

        # copy the site-packages into place
        ensure_dir(join(dirn, 'site-packages'))
        ensure_dir(self.ctx.get_python_install_dir(arch.arch))
        # TODO: Improve the API around walking and copying the files
        with current_directory(self.ctx.get_python_install_dir(arch.arch)):
            filens = list(walk_valid_filens(
                '.', self.site_packages_dir_blacklist,
                self.site_packages_filen_blacklist,
                excluded_dir_exceptions=self.site_packages_excluded_dir_exceptions))
            info("Copy {} files into the site-packages".format(len(filens)))
            for filen in filens:
                info(" - copy {}".format(filen))
                ensure_dir(join(dirn, 'site-packages', dirname(filen)))
                shutil.copy2(filen, join(dirn, 'site-packages', filen))

        # copy the python .so files into place
        python_build_dir = join(self.get_build_dir(arch.arch),
                                'android-build')
        python_lib_name = 'libpython' + self.link_version
        shprint(
            sh.cp,
            join(python_build_dir, python_lib_name + '.so'),
            join(self.ctx.bootstrap.dist_dir, 'libs', arch.arch)
        )

        info('Renaming .so files to reflect cross-compile')
        self.reduce_object_file_names(join(dirn, 'site-packages'))

        return join(dirn, 'site-packages')


recipe = Python3Recipe()
