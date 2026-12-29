import sys
import json
import subprocess
import importlib.util
from os.path import join
from glob import glob


class C:
    TARGET_PYTHON_PREFIX = globals().get("TARGET_PYTHON_PREFIX")
    PYTHON_MAJOR_VERSION = globals().get("PYTHON_MAJOR_VERSION", sys.version_info.major)
    PYTHON_MINOR_VERSION = globals().get("PYTHON_MINOR_VERSION", sys.version_info.minor)
    PLATFORM_TAG = globals().get("PLATFORM_TAG", sys.platform)
    PYTHON_SUFFIX = globals().get("PYTHON_SUFFIX", "")
    PYTHON_ABI_FLAGS = globals().get("PYTHON_ABI_FLAGS", "")


def handle_python_info():

    prefix = C.TARGET_PYTHON_PREFIX

    version = f"{C.PYTHON_MAJOR_VERSION}.{C.PYTHON_MINOR_VERSION}"
    ver_python = f"python{version}{C.PYTHON_ABI_FLAGS}"
    stdlib = join(prefix, "lib", ver_python)
    matches = glob(join(stdlib, "_sysconfigdata*.py"))
    if len(matches) != 1:
        raise RuntimeError(f"Expected one target sysconfig module in {stdlib}, found {len(matches)}")
    sysconfig_file = matches[0]

    spec = importlib.util.spec_from_file_location("_android_cfg", sysconfig_file)
    cfg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cfg)

    variables = cfg.build_time_vars
    free_threaded = bool(variables.get("Py_GIL_DISABLED"))
    if free_threaded != ("t" in C.PYTHON_ABI_FLAGS):
        raise RuntimeError(f"Target sysconfig ABI does not match {ver_python}")
    suffix = variables.get("EXT_SUFFIX") or C.PYTHON_SUFFIX
    expected_suffix_prefix = f".cpython-{C.PYTHON_MAJOR_VERSION}{C.PYTHON_MINOR_VERSION}t-"
    if free_threaded and not suffix.startswith(expected_suffix_prefix):
        raise RuntimeError(f"Unexpected free-threaded extension suffix: {suffix}")

    site_path = join(stdlib, "site-packages")

    android_paths = {
        "stdlib": stdlib,
        "platstdlib": stdlib,
        "purelib": site_path,
        "platlib": site_path,
        "include": join(prefix, f"include/{ver_python}/"),
        "platinclude": join(prefix, f"include/{ver_python}/"),
        "scripts": join(prefix, "bin"),
        "data": prefix,
    }

    print(
        json.dumps(
            {
                "variables": variables,
                "paths": android_paths,
                "sysconfig_paths": android_paths,
                "install_paths": android_paths,
                "version": version,
                "platform": C.PLATFORM_TAG,
                "is_pypy": False,
                "is_venv": False,
                "link_libpython": True,
                "suffix": suffix,
                "limited_api_suffix": ".abi3.so",
                "is_freethreaded": free_threaded,
            }
        )
    )


WHITELIST = {
    "python_info.py": handle_python_info,
}


args = sys.argv[1:]

if args:
    cmd = args[0]
    name = cmd.split("/")[-1]

    if name in WHITELIST:
        sys.exit(WHITELIST[name]())

sys.exit(subprocess.run([sys.executable] + args).returncode)
