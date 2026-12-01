#!/usr/bin/env python3

"""
The script that patches the Firefox source into the Camoufox source.
Based on LibreWolf's patch script:
https://gitlab.com/librewolf-community/browser/source/-/blob/main/scripts/librewolf-patches.py

Run:
    python3 scripts/patch.py <version> <release>
"""

import os
import glob
import platform
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass

from _mixin import (
    find_src_dir,
    get_moz_target,
    get_options,
    list_patches,
    mozilla_rust_version,
    run,
    temp_cd,
)
import pgo

options, args = get_options()


def _is_musl_host():
    """True when the build host is musl-based (Alpine and friends).

    Camoufox's asset mozconfigs assume a glibc host: they ship Mozilla's
    bootstrapped clang and use a glibc-trained PGO profile, and both are
    unusable on musl. musl's ldd prints its banner to stderr, not stdout, and
    platform.libc_ver() reports it directly on Python 3.10+, so check both.
    """
    if glob.glob('/lib/ld-musl-*.so.1'):
        return True
    if platform.libc_ver()[0] == 'musl':
        return True
    try:
        proc = subprocess.run(['ldd', '--version'], capture_output=True,
                              text=True)
    except OSError:
        return False
    return 'musl' in (proc.stdout + proc.stderr).lower()


IS_MUSL_HOST = _is_musl_host()

"""
Main patcher functions
"""


def reset_to_unpatched():
    """Reset this source repository without discovering a parent repository."""
    if not os.path.exists('.git'):
        return

    print("Resetting to unpatched state...")
    run('git reset --hard unpatched && ./mach clobber && git clean -fdx')


@dataclass
class Patcher:
    """Patch and prepare the Camoufox source"""

    moz_target: str
    target: str
    rust: str
    pgo_profile: str

    def camoufox_patches(self):
        """
        Apply all patches, or with --mozconfig-only retarget the patched tree
        """
        version, release = extract_args()
        with temp_cd(find_src_dir('.', version, release)):
            if not options.mozconfig_only:
                # Reset only when the source tree has its own local repository.
                # reset_to_unpatched()  # 跳过，因为没有 unpatched 标签

                # Re-copy additions and settings after reset
                print("Re-copying additions and settings...")
                run(f'bash ../scripts/copy-additions.sh {version} {release}')

            print(f'Using target: {self.moz_target}')
            self._write_mozconfig()

            if not options.mozconfig_only:
                failed_patches = []
                for patch_file in list_patches():
                    rejects = self._apply_and_check(patch_file)
                    if rejects:
                        failed_patches.append((patch_file, rejects))

                # Report failures
                if failed_patches:
                    print('\n' + '='*70)
                    print(f'ERROR: {len(failed_patches)} patch(es) failed to apply cleanly:')
                    print('='*70)
                    for patch_file, rejects in failed_patches:
                        print(f'\n{patch_file}:')
                        for reject in rejects:
                            print(f'  - {reject}')
                    print('='*70)
                    sys.exit(1)

            print('Complete!')

    def _apply_and_check(self, patch_file):
        """
        Apply a patch and check for reject files.
        Returns the reject files and any non-zero exit status, empty if it applied cleanly.
        """
        import time

        print(f"\n*** -> patch -p1 -i {patch_file}")
        sys.stdout.flush()

        # Record time before applying so we only detect .rej files from this patch
        start_time = time.time()

        # Apply patch interactively - don't capture stdout/stderr at all
        # This allows prompts to show immediately and user can respond
        # --forward flag: skip patches that appear to be already applied
        # --binary flag: preserve line endings (helps with CRLF vs LF differences)
        # -l flag: ignore whitespace differences
        result = subprocess.run(
            ['patch', '-p1', '--forward', '-l', '--binary', '-i', patch_file],
            stdin=sys.stdin,
            stdout=sys.stdout,
            stderr=sys.stderr,
            text=True
        )

        # After patch completes, search for any .rej files created during this patch
        rejects = []
        for root, dirs, files in os.walk('.'):
            for file in files:
                if file.endswith('.rej'):
                    reject_path = os.path.join(root, file)
                    if os.path.exists(reject_path):
                        # Only include if created after this patch started
                        if os.path.getmtime(reject_path) >= start_time:
                            rejects.append(reject_path)

        # Clean up .rej files so they don't interfere with subsequent patches
        for rej in rejects:
            os.remove(rej)

        if result.returncode != 0:
            rejects.append(f'patch exited with status {result.returncode}')
        return rejects

    def _write_mozconfig(self):
        """
        Write the mozconfig: the target, assets/base.mozconfig, then assets/<target>.mozconfig
        """
        # Set first: base.mozconfig picks stock's LTO mode for the target and
        # reads the profile. configure resolves rustc and cargo through rustup,
        # which honours RUSTUP_TOOLCHAIN.
        content = (f"CAMOUFOX_TARGET={self.moz_target}\n"
                   f"CAMOUFOX_PGO_PROFILE={self.pgo_profile}\n"
                   "ac_add_options --target=$CAMOUFOX_TARGET\n"
                   f"export RUSTUP_TOOLCHAIN={self.rust}\n\n")
        with open(os.path.join("..", "assets", "base.mozconfig"), encoding='utf-8') as f:
            content += f.read()
        # Linux has no mozconfig of its own
        target_mozconfig = os.path.join("..", "assets", f"{self.target}.mozconfig")
        if os.path.exists(target_mozconfig):
            with open(target_mozconfig, encoding='utf-8') as f:
                content += f.read()
        # Alpine/musl: Mozilla's bootstrapped toolchain and its PGO profile are
        # glibc binaries and unusable here. Appended last on purpose - a
        # repeated ac_add_options is resolved in favour of the last one, so
        # this has to come after base.mozconfig's --enable-bootstrap and
        # --enable-lto/--enable-profile-use. Full LTO also needs ~12 GB to
        # link libxul.so (daijro/camoufox#1095).
        if IS_MUSL_HOST:
            content += ("\n# --- Alpine/musl host overrides (must stay last) ---\n"
                        "ac_add_options --disable-bootstrap\n"
                        "ac_add_options --disable-profile-use\n"
                        "ac_add_options --disable-lto\n")

        print(f"-> Writing mozconfig, target is {self.moz_target}")
        with open("mozconfig", 'w', encoding='utf-8') as f:
            f.write(content)


RUST_TARGETS = {
    "linux": ("x86_64-unknown-linux-gnu", "aarch64-unknown-linux-gnu"),
    "windows": ("x86_64-pc-windows-msvc", "aarch64-pc-windows-msvc", "i686-pc-windows-msvc"),
    "macos": ("x86_64-apple-darwin", "aarch64-apple-darwin"),
}


def find_rustup():
    """The rustup binary the build drives.

    rustup.sh installs to ~/.cargo/bin, but a distro or Homebrew package puts
    it somewhere on PATH (/usr/bin, /opt/homebrew/bin). Look on PATH first,
    then the rustup.sh default, and fail loudly when neither exists.
    """
    rustup = shutil.which("rustup") or os.path.expanduser("~/.cargo/bin/rustup")
    if not os.access(rustup, os.X_OK):
        raise SystemExit(
            "rustup not found on PATH or at ~/.cargo/bin/rustup; "
            "install it with browser/scripts/install-deps.sh and open a new shell"
        )
    return rustup


def install_rust(rust, target):
    """Install the Rust release Mozilla builds this tree with, and its std for the target"""
    targets = ' '.join(f'--target {t}' for t in RUST_TARGETS[target])
    run(f'{shlex.quote(find_rustup())} toolchain install {rust} --profile minimal {targets}')


"""
Preparation
"""


def extract_args():
    """Get version and release from args"""
    if len(args) != 2:
        sys.stderr.write('error: please specify version and release of camoufox source')
        sys.exit(1)
    return args[0], args[1]


AVAILABLE_TARGETS = ["linux", "windows", "macos"]
AVAILABLE_ARCHS = ["x86_64", "arm64", "i686"]


def extract_build_target():
    """Get moz_target if passed to BUILD_TARGET environment variable"""

    if os.environ.get('BUILD_TARGET'):
        target, arch = os.environ['BUILD_TARGET'].split(',')
        assert target in AVAILABLE_TARGETS, f"Unsupported target: {target}"
        assert arch in AVAILABLE_ARCHS, f"Unsupported architecture: {arch}"
    else:
        # The documented build (README, AGENTS.md "Building") runs on Linux;
        # make build/run/edit-cfg assume the obj-x86_64-pc-linux-gnu objdir.
        target, arch = "linux", "x86_64"
    return target, arch


"""
Launcher
"""

if __name__ == "__main__":
    # Extract args
    VERSION, RELEASE = extract_args()

    TARGET, ARCH = extract_build_target()
    MOZ_TARGET = get_moz_target(TARGET, ARCH)

    # Check if the folder exists
    if not os.path.exists(f'camoufox-{VERSION}-{RELEASE}/configure.py'):
        sys.stderr.write('error: folder doesn\'t look like a Firefox folder.')
        sys.exit(1)

    RUST = mozilla_rust_version(f'camoufox-{VERSION}-{RELEASE}')
    install_rust(RUST, TARGET)
    if IS_MUSL_HOST:
        # The profile is glibc-trained and mozconfig here disables
        # --enable-profile-use, so fetching it would only cost a download.
        print("musl host: skipping the PGO profile fetch (profile-use is disabled)")
        PGO_PROFILE = ''
    else:
        PGO_PROFILE = pgo.fetch(TARGET, ARCH, VERSION)

    # Apply the patches
    patcher = Patcher(MOZ_TARGET, TARGET, RUST, PGO_PROFILE)
    patcher.camoufox_patches()

    sys.exit(0)  # ensure 0 exit code
