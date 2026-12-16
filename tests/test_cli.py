"""Exercise the real installer, HTTP requests, installed tools and filesystem changes."""

import hashlib
import http.server
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = os.name == "nt"
EXE = ".exe" if WINDOWS else ""
DRIVER = "sco.exe" if WINDOWS else "scoop"
HOST = (
    "x86_64-pc-windows-gnullvm"
    if WINDOWS
    else "aarch64-apple-darwin"
    if platform.system() == "Darwin" and platform.machine() == "arm64"
    else "x86_64-apple-darwin"
    if platform.system() == "Darwin"
    else "aarch64-unknown-linux-gnu"
    if platform.machine() == "aarch64"
    else "x86_64-unknown-linux-gnu"
)
DEFAULT = "x86_64-pc-windows-msvc-ucrt" if WINDOWS else HOST
ALTERNATE = (
    "x86_64-w64-windows-llvm-mingw-ucrt"
    if WINDOWS
    else "x86_64-apple-darwin"
    if "darwin" in HOST
    else HOST.removesuffix("-gnu") + "-musl"
)
MINGW = "x86_64-w64-windows-llvm-mingw-msvcrt"
INSTALLER_HOSTS = (
    "aarch64-apple-darwin",
    "x86_64-unknown-linux-gnu",
    "aarch64-unknown-linux-gnu",
    "x86_64-pc-windows-gnullvm",
)


class InstallerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = Path(
            os.environ.get("SCOOP_INSTALL_BINARY", ROOT / "target/debug" / ("scoop-install" + EXE))
        ).resolve()
        cls.support = tempfile.TemporaryDirectory(prefix="cli-support-", dir=ROOT / "tmp")
        cls.tool = Path(cls.support.name) / ("tool" + EXE)
        subprocess.run(
            [
                "rustc",
                "--edition",
                "2024",
                "-O",
                str(ROOT / "tests/tool.rs"),
                "-o",
                str(cls.tool),
            ],
            check=True,
        )
        cls.upgraded_binary = Path(cls.support.name) / ("scoop-install-new" + EXE)
        # Ask Cargo which artifacts belong to this build; old compiler outputs
        # may coexist in deps/ and must not be selected by filename or timestamp.
        build_args = ["cargo", "build", "--locked", "--message-format=json"]
        if cls.binary.parent.parent.name == HOST:
            build_args.extend(["--target", HOST])
        if cls.binary.parent.name == "release":
            build_args.append("--release")
        artifacts = {}
        library_paths = set()
        for line in subprocess.check_output(build_args, cwd=ROOT, text=True).splitlines():
            item = json.loads(line)
            if item["reason"] == "compiler-artifact":
                for filename in item["filenames"]:
                    library_paths.add(f"dependency={Path(filename).parent}")
                    if filename.endswith(".rlib"):
                        artifacts[item["target"]["name"]] = filename
            elif item["reason"] == "build-script-executed":
                library_paths.update(item["linked_paths"])
        compile_args = [
            "rustc",
            "--edition",
            "2024",
            "--target",
            HOST,
            "-O",
            str(ROOT / "tests/self_update.rs"),
            "-o",
            str(cls.upgraded_binary),
        ]
        for path in sorted(library_paths):
            compile_args.extend(["-L", path])
        for name in ("scoop_install", "anyhow", "clap"):
            compile_args.extend(["--extern", f"{name}={artifacts[name]}"])
        linker = os.environ.get(f"CARGO_TARGET_{HOST.upper().replace('-', '_')}_LINKER")
        if linker:
            compile_args.extend(["-C", f"linker={linker}"])
        subprocess.run(compile_args, check=True)

    @classmethod
    def tearDownClass(cls):
        cls.support.cleanup()

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="installation with spaces-", dir=ROOT / "tmp"
        )
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.home = self.root / "scoop home"
        self.site = self.root / "site"
        (self.site / "versions").mkdir(parents=True)
        self.requests = []
        self.request_times = {}
        self.responses = {}
        owner = self

        class Handler(http.server.SimpleHTTPRequestHandler):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, directory=owner.site, **kwargs)

            def do_GET(self):
                owner.requests.append(self.path)
                owner.request_times.setdefault(self.path, []).append(time.monotonic())
                responses = owner.responses.get(self.path)
                if responses:
                    status, body, length = responses.pop(0)
                    self.close_connection = True
                    if status is not None:
                        self.send_response(status)
                        self.send_header(
                            "Content-Length", str(len(body) if length is None else length)
                        )
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                    return
                super().do_GET()

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.environment = {
            **os.environ,
            "SCOOP_HOME": str(self.home),
            "SCOOP_DIST_SERVER": f"http://127.0.0.1:{server.server_port}",
        }
        # Fixture requests must reach the local server, independent of user proxies.
        for name in list(self.environment):
            if name.lower() in {"http_proxy", "https_proxy", "all_proxy", "no_proxy"}:
                self.environment.pop(name)
        self.environment.pop("SCOOP_TOOLCHAIN", None)
        self.environment.pop("SCOOP_INSTALL_HOST", None)
        self.environment.pop("SCOOP_INSTALL_SELF_UPDATE_EXE", None)
        self.environment.pop("SCOOP_INSTALL_TEST_EXIT", None)
        self.release("1.0.0")
        self.release("2.0.0")

    def cli(self, *args, success=True, environment=None, cwd=None, input=None):
        result = subprocess.run(
            [str(self.binary), *args],
            env=environment or self.environment,
            cwd=cwd or self.root,
            input=input,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if success:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def archive(self, version, component, files):
        path = self.site / version / f"{component}.tar.xz"
        path.parent.mkdir(exist_ok=True)
        with tarfile.open(path, "w:xz") as archive:
            for name, content in files.items():
                entry = tarfile.TarInfo("./" + name)
                entry.mode = 0o755 if name.startswith("bin/") else 0o644
                if isinstance(content, tuple):
                    entry.type, entry.linkname = content
                    archive.addfile(entry)
                else:
                    entry.size = len(content)
                    archive.addfile(entry, io.BytesIO(content))
        return {
            "path": f"../{version}/{component}.tar.xz",
            "size": path.stat().st_size,
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        }

    def release(self, version, *, gui=True, ios=False):
        tool = self.tool.read_bytes()
        files = {
            "VERSION": (version + "\n").encode(),
            f"bin/{DRIVER}": tool,
            "bin/scoopc" + EXE: tool,
            "bin/scoop-lsp" + EXE: tool,
        }
        files["bin/scoop-clang" + EXE] = (
            (tarfile.LNKTYPE, "./bin/scoopc" + EXE) if WINDOWS else (tarfile.SYMTYPE, "scoopc")
        )
        archives = {
            "bin": self.archive(version, "bin", files),
            "sources": self.archive(
                version,
                "sources",
                {
                    "src/scoop.core/Cone.toml": f'[cone]\nname = "scoop.core"\nversion = "{version}"\n'.encode(),
                    "include/scoop_ffi.h": b"public FFI header",
                },
            ),
            "tools": self.archive(version, "tools", {"tooling/language.vsix": b"VSIX"}),
            "vendor-llvm": self.archive(version, "vendor-llvm", {"vendor/llvm/README.md": b"LLVM"}),
            "vendor-common": self.archive(
                version, "vendor-common", {"vendor/upstream/source.c": b"upstream source"}
            ),
            "vendor-graphics": self.archive(
                version, "vendor-graphics", {"vendor/skia/README.md": b"Skia"}
            ),
        }
        lines = [
            f'schema = 2\nrelease = "{version}"\nversion = "{version}"\nrevision = "revision-{version}"\nsources = "sources"\ntools = "tools"\nvendor-llvm = "vendor-llvm"'
        ]
        ios_targets = ["aarch64-apple-ios", "aarch64-apple-ios-sim"] if ios else []
        available = [DEFAULT, ALTERNATE, *ios_targets]
        lines.append(
            f'[hosts."{HOST}"]\ndefault-target = "{DEFAULT}"\ntargets = {json.dumps(available)}\nbin = "bin"'
        )
        if ios:
            lines.append("ios = " + json.dumps(ios_targets))
        if HOST != "x86_64-pc-windows-gnullvm":
            lines.append(
                f'[hosts.x86_64-pc-windows-gnullvm]\ndefault-target = "{MINGW}"\ntargets = ["{MINGW}"]\nbin = "bin"'
            )
        targets = (
            {DEFAULT, ALTERNATE, MINGW}
            if HOST != "x86_64-pc-windows-gnullvm"
            else {DEFAULT, ALTERNATE}
        )
        for target in targets.union(ios_targets):
            base = "base-" + target
            archives[base] = self.archive(
                version, base, {f"lib/{target}/scoop.core.slib": b"prebuilt base"}
            )
            lines.append(f'[targets."{target}"]\nbase = "{base}"\nvendor-base = ["vendor-common"]')
            if gui:
                name = "gui-" + target
                archives[name] = self.archive(
                    version, name, {f"lib/{target}/scoop.window.slib": b"prebuilt GUI"}
                )
                lines.append(f'gui = "{name}"\nvendor-gui = ["vendor-graphics"]')
            if "mingw" in target:
                name = "native-" + target
                archives[name] = self.archive(
                    version, name, {f"lib/{target}/toolchain/crt.o": b"CRT input"}
                )
                lines.append(f'native = "{name}"')
        for component, archive in archives.items():
            lines.append(f'[archives."{component}"]')
            lines.extend(
                f"{key} = {value if isinstance(value, int) else chr(34) + value + chr(34)}"
                for key, value in archive.items()
            )
        (self.site / "versions" / f"{version}.toml").write_text("\n".join(lines) + "\n")
        (self.site / "latest.toml").write_text(
            f'schema = 1\nrelease = "{version}"\nmanifest = "versions/{version}.toml"\n'
        )

    def install(self, version="1.0.0", *args):
        return self.cli("toolchain", "install", version, "--skip-docs", *args)

    def terminal_install(self, version, term="xterm"):
        import errno
        import pty

        master, slave = pty.openpty()
        output = bytearray()

        def read_terminal():
            while True:
                try:
                    chunk = os.read(master, 65536)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not chunk:
                    break
                output.extend(chunk)

        reader = threading.Thread(target=read_terminal, daemon=True)
        reader.start()
        try:
            result = subprocess.run(
                [str(self.binary), "toolchain", "install", version, "--skip-docs"],
                env={**self.environment, "TERM": term},
                cwd=self.root,
                stdout=subprocess.PIPE,
                stderr=slave,
                timeout=30,
                check=False,
            )
        finally:
            os.close(slave)
            reader.join(timeout=5)
            os.close(master)
        self.assertFalse(reader.is_alive(), "Terminal reader did not finish")
        self.assertEqual(result.returncode, 0, result.stdout + output)
        return result.stdout, output.decode("utf-8")

    def assert_download_cache_clean(self):
        for path in (self.home / "downloads").iterdir():
            if path.suffix != ".lock":
                self.assertEqual(
                    path.name, hashlib.sha256(path.read_bytes()).hexdigest() + ".tar.xz"
                )

    def installed(self, version="1.0.0", host=HOST):
        return self.home / "toolchains" / f"{version}-{host}"

    def state(self, version="1.0.0"):
        return tomllib.loads((self.installed(version) / ".scoop-install/state.toml").read_text())

    def default(self):
        return tomllib.loads((self.home / "settings.toml").read_text())["default"]

    def installer_release(self, version="99.0.0", content=None):
        directory = self.site / "installers" / version
        directory.mkdir(parents=True, exist_ok=True)
        if content is None:
            content = self.upgraded_binary.read_bytes()
        for host in INSTALLER_HOSTS:
            name = f"scoop-install-{host}" + (".exe" if "windows" in host else "")
            (directory / name).write_bytes(content)
        subprocess.run(
            [sys.executable, str(ROOT / "tools/installer_manifest.py"), version, str(directory)],
            check=True,
        )
        (directory / "latest.toml").replace(directory.parent / "latest.toml")
        return directory / (f"scoop-install-{HOST}" + EXE)

    def use_managed_installer(self):
        self.binary = self.home / "bin" / ("scoop-install" + EXE)

    def use_standalone_installer(self):
        directory = self.root / "standalone 中文 installer"
        directory.mkdir()
        binary = directory / ("scoop-install" + EXE)
        shutil.copy2(self.binary, binary)
        self.binary = binary

    def assert_installer_unchanged(self, original):
        self.assertEqual(self.binary.read_bytes(), original)
        self.assertEqual(self.default(), "1.0.0")
        self.assertFalse(self.installed("2.0.0").exists())
        self.assertFalse(
            any(path == "/latest.toml" or path.startswith("/2.0.0/") for path in self.requests)
        )
        self.assertEqual(list((self.home / "tmp").iterdir()), [])

    def proxy(self, *args, environment=None, cwd=None):
        return subprocess.run(
            [str(self.home / "bin" / DRIVER), *args],
            env=environment or self.environment,
            cwd=cwd or self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )

    def bundled_release(
        self, version, targets=(DEFAULT, ALTERNATE), *, ios=(), extras=(), aliases=None
    ):
        ids = ["toolchain-" + HOST, *extras, *("target-" + t for t in targets)]
        entries = [
            {f"bin/{DRIVER}": self.tool.read_bytes(), "VERSION": version.encode()},
            *({f"{name}/skill.txt": version.encode()} for name in extras),
            *(
                {
                    f"lib/{target}/scoop.core.slib": b"core",
                    f"docs/{target}/index.html": b"bundled API",
                }
                for target in targets
            ),
        ]
        lines = [
            "schema = 3",
            f'version = "{version}"',
            f'release = "{version}"',
            'revision = "new"',
            *(f'{name} = "{value}"' for name, value in (aliases or {}).items()),
            f'[hosts."{HOST}"]',
            f'toolchain = "{ids[0]}"',
            f'default-target = "{DEFAULT}"',
            f"targets = {json.dumps(targets)}",
        ]
        if ios:
            lines.append(f"ios = {json.dumps(ios)}")
        for target in targets:
            lines.extend([f'[targets."{target}"]', f'target = "target-{target}"'])
        for name, files in zip(ids, entries, strict=True):
            archive = self.archive(version, name, files)
            lines += [
                f'[archives."{name}"]',
                *(f"{key} = {json.dumps(value)}" for key, value in archive.items()),
            ]
        (self.site / "versions" / f"{version}.toml").write_text("\n".join(lines) + "\n")

    def test_release_without_optional_components(self):
        self.bundled_release("3.0.0", extras=["foreign-host"])
        path = self.site / "versions/3.0.0.toml"
        with path.open("a") as manifest:
            manifest.write(
                f'[hosts.other]\ntoolchain = "foreign-host"\ndefault-target = "{DEFAULT}"\ntargets = ["{DEFAULT}"]\n'
            )
        self.install("3.0.0")
        self.requests.clear()
        self.assertEqual(self.cli("component", "list").stdout, "")
        for command in ("add", "remove"):
            for name in (
                "tooling",
                "ios",
                "gui",
                "foreign-host",
                "target-" + ALTERNATE,
                "toolchain-" + HOST,
            ):
                self.assertIn(name, self.cli("component", command, name, success=False).stderr)
        self.assertFalse(self.requests)
        self.cli("target", "add", ALTERNATE)
        self.assertEqual(self.requests, [f"/3.0.0/target-{ALTERNATE}.tar.xz"])

    def test_invalid_component_reference_fails_before_archive_download(self):
        for aliases in (
            {"symbols": "missing"},
            {"symbols": "toolchain-" + HOST},
            {"symbols": "target-" + ALTERNATE},
            {"one": "symbols", "two": "symbols"},
            {"manuals": "symbols"},
        ):
            with self.subTest(aliases=aliases):
                self.bundled_release("3.0.0", extras=["symbols", "manuals"], aliases=aliases)
                self.requests.clear()
                self.cli("toolchain", "install", "3.0.0", success=False)
                self.assertEqual(self.requests, ["/versions/3.0.0.toml"])
                self.assertFalse(self.installed("3.0.0").exists())

    def test_components_follow_manifest_names_across_updates(self):
        self.bundled_release(
            "3.0.0", extras=["tooling", "symbols-a", "gui"], aliases={"symbols": "symbols-a"}
        )
        self.install("3.0.0", "--component", "gui,symbols")
        self.assertNotIn("/3.0.0/tooling.tar.xz", self.requests)
        self.assertEqual(
            self.cli("component", "list").stdout.splitlines(),
            ["gui (installed)", "symbols (installed)", "tooling"],
        )
        self.cli("component", "add", "tooling", "--target", DEFAULT, success=False)
        self.cli("component", "add", "tooling")
        self.cli("component", "remove", "gui")
        self.assertFalse((self.installed("3.0.0") / "gui/skill.txt").exists())
        self.bundled_release(
            "3.1.0", extras=["symbols-b", "manuals"], aliases={"symbols": "symbols-b"}
        )
        self.requests.clear()
        self.cli("update", "3.1.0", "--no-self-update")
        self.assertEqual(
            self.cli("component", "list", "--installed").stdout.splitlines(),
            ["symbols (installed)"],
        )
        self.assertNotIn("/3.1.0/manuals.tar.xz", self.requests)
        self.assertTrue((self.installed("3.1.0") / "symbols-b/skill.txt").is_file())
        self.assertTrue((self.installed("3.0.0") / "tooling/skill.txt").is_file())
        self.bundled_release("3.2.0")
        self.cli("update", "3.2.0", "--no-self-update")
        self.assertEqual(self.cli("component", "list").stdout, "")
        self.assertEqual(
            set(self.state("3.2.0")["components"]), {"toolchain-" + HOST, "target-" + DEFAULT}
        )

    def test_legacy_update_can_drop_tools_and_ungroup_targets(self):
        ios = ["aarch64-apple-ios", "aarch64-apple-ios-sim"]
        self.install("1.0.0", "--component", "gui")
        self.bundled_release("3.0.0", [DEFAULT, *ios], ios=ios)
        self.cli("update", "3.0.0", "--no-self-update")
        self.assertEqual(self.cli("component", "list").stdout.splitlines(), ["ios"])
        self.cli("component", "add", "ios")
        self.bundled_release("3.1.0", [DEFAULT, *ios])
        self.cli("update", "3.1.0", "--no-self-update")
        self.assertEqual(self.cli("component", "list").stdout, "")
        self.assertEqual(
            self.cli("target", "list", "--installed").stdout.splitlines(),
            [t + " (installed)" for t in (DEFAULT, *ios)],
        )

    def test_shared_targets_upgrades_and_legacy_host_limits(self):
        ios = ["aarch64-apple-ios", "aarch64-apple-ios-sim"]
        targets = [DEFAULT, MINGW, *ios]
        self.bundled_release(
            "3.0.0", targets, ios=ios, extras=["tooling"], aliases={"tooling": "tooling"}
        )
        self.install("3.0.0")
        self.requests.clear()
        self.assertEqual(
            self.cli("target", "list", "--installed").stdout.splitlines(),
            [DEFAULT + " (installed)"],
        )
        self.assertIn(MINGW, self.cli("target", "list").stdout)
        self.assertFalse(self.requests)
        self.cli("target", "add", MINGW)
        self.cli("target", "add", MINGW)
        self.assertEqual(self.requests, [f"/3.0.0/target-{MINGW}.tar.xz"])
        self.cli("component", "add", "ios")
        self.cli("component", "add", "tooling")
        old = self.state("3.0.0")
        self.bundled_release("3.1.0", [DEFAULT])
        self.requests.clear()
        result = self.cli("update", "3.1.0", "--no-self-update", success=False)
        for t in targets[1:]:
            self.assertIn(t, result.stderr)
        self.assertEqual(self.requests, ["/versions/3.1.0.toml"])
        self.assertEqual(self.default(), "3.0.0")
        self.assertEqual(self.state("3.0.0"), old)
        self.bundled_release(
            "3.2.0", targets, ios=ios, extras=["tooling"], aliases={"tooling": "tooling"}
        )
        self.cli("update", "3.2.0", "--no-self-update")
        self.assertEqual(self.state("3.2.0")["components"], old["components"])
        self.cli("target", "remove", ios[0])
        installed = self.cli("target", "list", "--installed").stdout.splitlines()
        self.assertIn(ios[1] + " (installed)", installed)
        self.assertNotIn(ios[0] + " (installed)", installed)
        self.assertIn(MINGW, (self.installed("3.2.0") / "docs/index.html").read_text())
        self.bundled_release("3.3.0", targets)
        path = self.site / "versions/3.3.0.toml"
        path.write_text(path.read_text().replace(json.dumps(targets), json.dumps([DEFAULT])))
        self.install("3.3.0")
        self.requests.clear()
        result = self.cli("target", "add", MINGW, "--toolchain", "3.3.0", success=False)
        self.assertIn("3.3.0", result.stderr)
        self.assertFalse(self.requests)

    def test_bundled_targets_and_independent_tooling(self):
        v = "3.0.0"
        self.bundled_release(v, extras=["tooling"], aliases={"tooling": "tooling"})
        self.install(v)
        self.assertFalse((self.installed(v) / "docs/index.html").exists())
        self.assertTrue((self.installed(v) / "docs" / DEFAULT / "index.html").is_file())
        self.assertEqual(
            set(self.state(v)["components"]), {"toolchain-" + HOST, "target-" + DEFAULT}
        )
        self.cli("component", "add", "tooling")
        self.cli("target", "add", ALTERNATE)
        self.cli("component", "remove", "tooling")
        self.cli("target", "remove", DEFAULT)
        root = self.installed(v)
        self.assertFalse((root / "tooling/skill.txt").exists())
        self.assertFalse((root / "docs" / DEFAULT / "index.html").exists())
        self.assertEqual((root / "docs" / ALTERNATE / "index.html").read_bytes(), b"bundled API")
        self.assertIn(ALTERNATE, (root / "docs/index.html").read_text())
        self.assertEqual(self.requests.count(f"/{v}/toolchain-{HOST}.tar.xz"), 1)

    def test_update_converts_legacy_selections_to_complete_targets(self):
        self.install("1.0.0", "--target", ALTERNATE, "--component", "gui")
        self.bundled_release("3.0.0", extras=["tooling"], aliases={"tooling": "tooling"})
        self.cli("update", "3.0.0")
        self.assertEqual(
            set(self.state("3.0.0")["components"]),
            {"toolchain-" + HOST, "tooling", "target-" + ALTERNATE},
        )

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_restarts_new_manager_and_preserves_toolchain_selection(self):
        self.install("1.0.0", "--target", ALTERNATE, "--component", "gui,vendor")
        custom = self.home / "bin" / ("scoop-user-command" + EXE)
        custom.write_bytes(b"user-owned executable")
        self.installer_release()
        self.use_managed_installer()
        self.requests.clear()
        result = self.cli("update", "--skip-docs")
        installer_path = f"/installers/99.0.0/scoop-install-{HOST}{EXE}"
        self.assertEqual(self.requests[:2], ["/installers/latest.toml", installer_path])
        self.assertEqual(self.requests.count("/installers/latest.toml"), 1)
        self.assertEqual(self.requests.count(installer_path), 1)
        self.assertIn("Running upgraded scoop-install test fixture", result.stderr)
        self.assertIn("continuing toolchain update", result.stderr)
        self.assertEqual(self.cli("--version").stdout.strip(), "scoop-install 99.0.0")
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())
        self.assertEqual(custom.read_bytes(), b"user-owned executable")
        self.assertEqual(self.default(), "2.0.0")
        components = self.state("2.0.0")["components"]
        self.assertIn("gui-" + ALTERNATE, components)
        self.assertIn("vendor-llvm", components)
        self.assertNotIn("base-" + DEFAULT, components)
        self.assertTrue(self.installed("1.0.0").is_dir())
        self.assertEqual(self.proxy("--version").stdout.strip(), "2.0.0")
        self.assertEqual(
            (self.home / "bin" / DRIVER).read_bytes(), self.upgraded_binary.read_bytes()
        )
        notices = self.home / "share/licenses/scoop-install/THIRD-PARTY.txt"
        self.assertEqual(notices.read_bytes(), (ROOT / "licenses/THIRD-PARTY.txt").read_bytes())
        if not WINDOWS:
            self.assertEqual(list((self.home / "tmp").iterdir()), [])

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_updates_standalone_copy_and_preserves_explicit_arguments(self):
        self.install()
        self.installer_release()
        self.use_standalone_installer()
        self.requests.clear()
        environment = {
            **self.environment,
            "SCOOP_HOME": str(self.root / "unused home"),
            "SCOOP_DIST_SERVER": "http://127.0.0.1:1",
        }
        result = self.cli(
            "--home",
            str(self.home),
            "update",
            "2.0.0",
            "--manifest",
            "versions/2.0.0.toml",
            "--skip-docs",
            "--dist-server",
            self.environment["SCOOP_DIST_SERVER"],
            environment=environment,
            cwd=self.site,
        )
        self.assertIn("Running upgraded scoop-install test fixture", result.stderr)
        self.assertEqual(self.default(), "2.0.0")
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())
        self.assertEqual(
            (self.home / "bin" / ("scoop-install" + EXE)).read_bytes(),
            self.upgraded_binary.read_bytes(),
        )
        self.assertEqual(len(self.requests), 2)
        self.assertFalse((self.root / "unused home").exists())
        self.assertFalse((self.installed("2.0.0") / "docs/index.html").exists())

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_survives_a_subsequent_toolchain_failure(self):
        self.install("1.0.0", "--component", "gui")
        self.release("2.0.0", gui=False)
        self.installer_release()
        self.use_managed_installer()
        self.requests.clear()
        result = self.cli("update", "--skip-docs", success=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("Running upgraded scoop-install test fixture", result.stderr)
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())
        self.assertEqual(self.default(), "1.0.0")
        self.assertFalse(self.installed("2.0.0").exists())
        self.assertFalse(any(path.startswith("/2.0.0/") for path in self.requests))

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_preserves_the_replacement_exit_code(self):
        self.install()
        self.installer_release()
        self.use_managed_installer()
        result = self.cli(
            "update",
            "--skip-docs",
            success=False,
            environment={**self.environment, "SCOOP_INSTALL_TEST_EXIT": "37"},
        )
        self.assertEqual(result.returncode, 37)
        self.assertEqual(self.default(), "1.0.0")
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_runs_before_requiring_a_default_toolchain(self):
        self.installer_release()
        self.use_standalone_installer()
        result = self.cli("update", success=False)
        self.assertIn("No default toolchain to update", result.stderr)
        self.assertIn("Running upgraded scoop-install test fixture", result.stderr)
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())
        self.assertFalse((self.home / "settings.toml").exists())

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_checksum_failure_preserves_installer_and_toolchain(self):
        self.install()
        binary = self.installer_release()
        content = binary.read_bytes()
        binary.write_bytes(bytes([content[0] ^ 1]) + content[1:])
        self.use_managed_installer()
        original = self.binary.read_bytes()
        self.requests.clear()
        result = self.cli("update", "--skip-docs", success=False)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertNotIn("retrying", result.stderr)
        self.assertEqual(len(self.requests), 2)
        self.assert_installer_unchanged(original)

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_incomplete_binary_retries_then_preserves_original(self):
        self.install()
        binary = self.installer_release()
        binary.write_bytes(binary.read_bytes()[:100])
        self.use_managed_installer()
        original = self.binary.read_bytes()
        self.requests.clear()
        result = self.cli("update", "--skip-docs", success=False)
        self.assertIn("failed after 4 attempts", result.stderr)
        self.assertIn("Incomplete archive", result.stderr)
        self.assertEqual(result.stderr.count("retrying in"), 3)
        self.assertEqual(self.requests.count(f"/installers/99.0.0/scoop-install-{HOST}{EXE}"), 4)
        self.assert_installer_unchanged(original)

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_retries_index_and_interrupted_binary_download(self):
        self.install()
        binary = self.installer_release()
        content = binary.read_bytes()
        self.responses["/installers/latest.toml"] = [(503, b"busy", None)]
        path = f"/installers/99.0.0/scoop-install-{HOST}{EXE}"
        self.responses[path] = [
            (429, b"limited", None),
            (200, content[: len(content) // 2], len(content)),
        ]
        self.use_managed_installer()
        self.requests.clear()
        result = self.cli("update", "--skip-docs")
        self.assertEqual(self.requests.count("/installers/latest.toml"), 2)
        self.assertEqual(self.requests.count(path), 3)
        self.assertEqual(result.stderr.count("retrying in"), 3)
        self.assertEqual(self.binary.read_bytes(), content)
        self.assertEqual(self.default(), "2.0.0")

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_missing_binary_does_not_retry_or_update_toolchain(self):
        self.install()
        self.installer_release().unlink()
        self.use_managed_installer()
        original = self.binary.read_bytes()
        self.requests.clear()
        result = self.cli("update", "--skip-docs", success=False)
        self.assertIn("404", result.stderr)
        self.assertNotIn("retrying", result.stderr)
        self.assertEqual(len(self.requests), 2)
        self.assert_installer_unchanged(original)

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_rejects_a_wrong_version_or_invalid_executable(self):
        self.install()
        self.use_managed_installer()
        original = self.binary.read_bytes()
        for content in (original, b"not an executable"):
            with self.subTest(valid_executable=content == original):
                self.installer_release(content=content)
                self.requests.clear()
                self.cli("update", "--skip-docs", success=False)
                self.assertEqual(len(self.requests), 2)
                self.assert_installer_unchanged(original)

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_download_uses_native_host_instead_of_toolchain_override(self):
        self.install()
        self.installer_release()
        self.use_managed_installer()
        self.requests.clear()
        self.cli("--host", ALTERNATE, "update", "--skip-docs", success=False)
        self.assertEqual(
            self.requests[:2],
            ["/installers/latest.toml", f"/installers/99.0.0/scoop-install-{HOST}{EXE}"],
        )
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())
        self.assertEqual(self.default(), "1.0.0")

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_works_with_a_local_distribution_server(self):
        self.install()
        self.installer_release()
        self.use_managed_installer()
        self.requests.clear()
        self.cli("--dist-server", str(self.site), "update", "--skip-docs")
        self.assertEqual(self.requests, [])
        self.assertEqual(self.default(), "2.0.0")
        self.assertEqual(self.binary.read_bytes(), self.upgraded_binary.read_bytes())

    def test_update_can_explicitly_skip_self_update(self):
        self.install()
        self.installer_release()
        original = (self.home / "bin" / ("scoop-install" + EXE)).read_bytes()
        self.requests.clear()
        self.cli("update", "--no-self-update", "--skip-docs")
        self.assertFalse(any(path.startswith("/installers/") for path in self.requests))
        self.assertEqual(self.default(), "2.0.0")
        self.assertEqual((self.home / "bin" / ("scoop-install" + EXE)).read_bytes(), original)

    def test_update_does_not_download_equal_or_older_installers(self):
        self.install()
        current = self.cli("--version").stdout.split()[-1]
        for version in (current, "0.0.1", current.split("+")[0] + "+build.1"):
            with self.subTest(version=version):
                self.installer_release(version)
                self.cli("default", "1.0.0")
                self.requests.clear()
                self.cli("update", "--skip-docs")
                self.assertEqual(self.requests.count("/installers/latest.toml"), 1)
                self.assertFalse(
                    any(path.startswith(f"/installers/{version}/") for path in self.requests)
                )
                self.assertEqual(self.default(), "2.0.0")

    def test_update_continues_when_installer_index_is_missing_or_invalid(self):
        self.install()
        self.requests.clear()
        result = self.cli("update", "--skip-docs")
        self.assertIn("Could not check for scoop-install updates", result.stderr)
        self.assertIn("404", result.stderr)
        self.assertEqual(self.default(), "2.0.0")
        directory = self.site / "installers"
        directory.mkdir()
        for text in (
            "invalid TOML",
            'schema = 2\nversion = "99.0.0"\n[installers]\n',
            'schema = 1\nversion = "../../invalid"\n[installers]\n',
        ):
            with self.subTest(index=text):
                (directory / "latest.toml").write_text(text)
                self.cli("default", "1.0.0")
                result = self.cli("update", "--skip-docs")
                self.assertIn("Could not check for scoop-install updates", result.stderr)
                self.assertEqual(self.default(), "2.0.0")

    def test_update_continues_when_no_installer_is_published_for_native_host(self):
        self.install()
        directory = self.site / "installers"
        directory.mkdir()
        (directory / "latest.toml").write_text('schema = 1\nversion = "99.0.0"\n[installers]\n')
        self.requests.clear()
        result = self.cli("update", "--skip-docs")
        self.assertIn("No scoop-install 99.0.0 binary is published", result.stderr)
        self.assertEqual(self.requests[0], "/installers/latest.toml")
        self.assertEqual(self.default(), "2.0.0")

    @unittest.skipUnless(HOST in INSTALLER_HOSTS, "no installer release for this host")
    def test_self_update_rejects_invalid_archive_metadata_before_downloading(self):
        self.install()
        self.installer_release()
        self.use_managed_installer()
        original = self.binary.read_bytes()
        index = self.site / "installers/latest.toml"
        text = index.read_text()
        archive = tomllib.loads(text)["installers"][HOST]
        changes = (
            (f'path = "{archive["path"]}"', 'path = "../../scoop-install"'),
            (f'sha256 = "{archive["sha256"]}"', 'sha256 = "invalid"'),
            (f"size = {archive['size']}", "size = 0"),
        )
        for old, new in changes:
            with self.subTest(field=old.split(" = ")[0]):
                index.write_text(text.replace(old, new))
                self.requests.clear()
                self.cli("update", "--skip-docs", success=False)
                self.assertEqual(self.requests, ["/installers/latest.toml"])
                self.assert_installer_unchanged(original)

    def test_explicit_target_replaces_default_and_reuses_installed_components(self):
        self.install("1.0.0", "--target", ALTERNATE)
        self.assertFalse((self.installed() / "lib" / DEFAULT).exists())
        self.assertTrue((self.installed() / "lib" / ALTERNATE / "scoop.core.slib").is_file())
        self.assertFalse(any("vendor.tar.xz" in path or "gui-" in path for path in self.requests))
        self.assertFalse((self.installed() / "vendor").exists())
        requests = list(self.requests)
        self.install("1.0.0", "--target", ALTERNATE)
        self.assertEqual(self.requests, requests)
        self.assertEqual(self.proxy("--version").stdout.strip(), "1.0.0")
        self.assertEqual(
            self.cli("run", "1.0.0", "scoop-clang", "--version").stdout.strip(), "1.0.0"
        )
        self.assertTrue((self.site / "1.0.0/bin.tar.xz").is_file())

    def test_update_from_previously_installed_schema_one(self):
        self.install("1.0.0", "--component", "vendor,gui")
        path = self.installed() / ".scoop-install/state.toml"
        old = (
            (self.site / "versions/1.0.0.toml")
            .read_text()
            .replace("schema = 2", "schema = 1")
            .replace('tools = "tools"', "")
            .replace('vendor-llvm = "vendor-llvm"', 'vendor = "vendor-llvm"')
        )
        previous = self.state()
        prefix = f'host = "{HOST}"\nmanifest_url = "{previous["manifest_url"]}"\ncomponents = {json.dumps(previous["components"])}\n[manifest]\n'
        path.write_text(
            prefix
            + old.replace("[hosts.", "[manifest.hosts.")
            .replace("[targets.", "[manifest.targets.")
            .replace("[archives.", "[manifest.archives.")
        )
        self.cli("update", "--skip-docs")
        new = self.state("2.0.0")
        self.assertTrue(new["selection"]["vendor"])
        self.assertEqual(new["selection"]["gui"], [DEFAULT])
        self.assertIn("tools", new["components"])

    def test_ios_group_and_separate_target_survive_update(self):
        device, simulator = "aarch64-apple-ios", "aarch64-apple-ios-sim"
        self.release("1.0.0", ios=True)
        self.install("1.0.0", "--target", device)
        self.assertFalse((self.installed() / "lib" / simulator).exists())
        self.cli("component", "add", "ios", "--skip-docs")
        for target in (device, simulator):
            self.assertTrue((self.installed() / "lib" / target / "scoop.window.slib").is_file())
        self.release("2.0.0", ios=True)
        self.cli("update", "--skip-docs")
        self.cli("component", "remove", "ios", "--skip-docs")
        self.assertTrue((self.installed("2.0.0") / "lib" / device / "scoop.core.slib").is_file())
        self.assertFalse((self.installed("2.0.0") / "lib" / simulator).exists())

    def test_target_vendor_selection_shares_archives_without_installing_binaries(self):
        self.install()
        for target in (DEFAULT, ALTERNATE):
            self.cli("component", "add", "vendor-gui", "--target", target)
        self.assertEqual(self.requests.count("/1.0.0/vendor-graphics.tar.xz"), 1)
        self.assertFalse((self.installed() / "lib" / ALTERNATE).exists())
        self.cli("component", "remove", "vendor-gui", "--target", DEFAULT)
        self.assertTrue((self.installed() / "vendor/skia/README.md").exists())
        self.cli("update", "--skip-docs")
        self.assertEqual(self.state("2.0.0")["selection"]["vendor-gui"], [ALTERNATE])
        self.cli("component", "remove", "vendor-gui", "--target", ALTERNATE)
        self.assertFalse((self.installed("2.0.0") / "vendor/skia/README.md").exists())

    def test_component_add_remove_retains_unowned_files_and_dependencies(self):
        self.install()
        self.cli("component", "add", "gui", "--target", ALTERNATE, "--skip-docs")
        self.cli("component", "add", "vendor", "--skip-docs")
        custom = self.installed() / "lib" / ALTERNATE / "custom.txt"
        custom.write_text("user input")
        self.cli("component", "remove", "sources", success=False)
        self.cli("target", "remove", ALTERNATE)
        self.assertEqual(custom.read_text(), "user input")
        self.assertFalse((custom.parent / "scoop.window.slib").exists())
        self.cli("component", "remove", "vendor")
        self.assertFalse((self.installed() / "vendor/upstream/source.c").exists())
        self.assertEqual(sum(path.endswith("sources.tar.xz") for path in self.requests), 1)
        self.cli("toolchain", "remove", "1.0.0", success=False)

    def test_custom_home_proxies_work_without_an_environment_override(self):
        environment = dict(self.environment)
        environment.pop("SCOOP_HOME")
        environment["USERPROFILE" if WINDOWS else "HOME"] = str(self.root / "user")
        self.cli(
            "--home",
            str(self.home),
            "toolchain",
            "install",
            "1.0.0",
            "--skip-docs",
            environment=environment,
        )
        result = self.proxy("child", environment=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "1.0.0")
        result = subprocess.run(
            [str(self.home / "bin" / ("scoop-install" + EXE)), "show"],
            env=environment,
            cwd=self.root,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("1.0.0", result.stdout)
        self.assertFalse((self.root / "user" / ".scoop").exists())

    def test_project_environment_override_arguments_child_and_exit_status(self):
        self.install()
        self.install("2.0.0")
        project = self.root / "project"
        nested = project / "nested"
        nested.mkdir(parents=True)
        pin = project / "scoop-toolchain.toml"
        pin.write_text(f'[toolchain]\nversion = "2.0.0"\ntargets = ["{ALTERNATE}"]\n')
        missing = self.proxy("--version", cwd=nested)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("target add", missing.stderr)
        self.cli("target", "add", ALTERNATE, "--toolchain", "2.0.0", "--skip-docs")
        self.assertEqual(self.proxy("--version", cwd=nested).stdout.strip(), "2.0.0")
        env = {**self.environment, "SCOOP_TOOLCHAIN": "1.0.0"}
        self.assertEqual(
            self.proxy("--version", environment=env, cwd=nested).stdout.strip(), "1.0.0"
        )
        self.assertEqual(
            self.proxy("+2.0.0", "child", environment=env, cwd=nested).stdout.strip(),
            "2.0.0",
        )
        result = self.proxy("+1.0.0", "hello world", "中文", cwd=nested)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(nested), result.stdout)
        self.assertIn("hello world", result.stdout)
        self.assertEqual(self.proxy("exit").returncode, 37)
        self.assertEqual(
            self.cli("run", "1.0.0", "scoop", "stdin", input="hello\n").stdout,
            "hello\n",
        )

    def test_update_preserves_selection_and_rejects_unavailable_gui_before_downloading(
        self,
    ):
        self.install("1.0.0", "--target", ALTERNATE, "--component", "gui,vendor")
        self.release("2.0.0", gui=False)
        self.cli("update", "--skip-docs", success=False)
        self.assertEqual(self.default(), "1.0.0")
        self.assertFalse(any(path.startswith("/2.0.0/") for path in self.requests))
        self.release("2.0.0")
        self.cli("update", "--skip-docs")
        self.assertEqual(self.default(), "2.0.0")
        components = self.state("2.0.0")["components"]
        self.assertIn("gui-" + ALTERNATE, components)
        self.assertIn("vendor-llvm", components)
        self.assertNotIn("base-" + DEFAULT, components)
        self.cli("toolchain", "remove", "1.0.0")
        self.assertFalse(self.installed().exists())

    def test_failed_archive_leaves_old_default_and_no_partial_toolchain(self):
        self.install()
        damaged = self.site / "2.0.0/sources.tar.xz"
        damaged.write_bytes(b"incomplete download")
        result = self.cli("update", "--skip-docs", success=False)
        self.assertIn("failed after 4 attempts", result.stderr)
        self.assertIn("Incomplete archive", result.stderr)
        for delay in (1, 2, 4):
            self.assertIn(f"retrying in {delay}s", result.stderr)
        self.assertEqual(result.stderr.count("retrying in"), 3)
        attempts = self.request_times["/2.0.0/sources.tar.xz"]
        self.assertEqual(len(attempts), 4)
        for earlier, later, delay in zip(attempts, attempts[1:], (1, 2, 4)):
            self.assertGreaterEqual(later - earlier, delay - 0.05)
        self.assertEqual(self.default(), "1.0.0")
        self.assertFalse(self.installed("2.0.0").exists())
        self.assertEqual(self.proxy("--version").stdout.strip(), "1.0.0")
        self.assertEqual(list((self.home / "tmp").iterdir()), [])
        self.assert_download_cache_clean()

    def test_transient_http_errors_retry_latest_manifest_and_archive(self):
        self.responses["/latest.toml"] = [(503, b"busy", None), (429, b"limited", None)]
        self.responses["/versions/2.0.0.toml"] = [(408, b"timeout", None)]
        self.responses["/2.0.0/bin.tar.xz"] = [(502, b"gateway", None)]
        result = self.install("latest")
        self.assertEqual(self.requests.count("/latest.toml"), 3)
        self.assertEqual(self.requests.count("/versions/2.0.0.toml"), 2)
        self.assertEqual(self.requests.count("/2.0.0/bin.tar.xz"), 2)
        self.assertEqual(result.stderr.count("retrying in"), 4)
        self.assertEqual(self.proxy("--version").stdout.strip(), "2.0.0")
        self.assert_download_cache_clean()

    def test_interrupted_responses_restart_manifest_and_archive_from_zero(self):
        manifest = (self.site / "versions/1.0.0.toml").read_bytes()
        archive = (self.site / "1.0.0/bin.tar.xz").read_bytes()
        self.responses["/versions/1.0.0.toml"] = [
            (200, manifest[: len(manifest) // 2], len(manifest))
        ]
        self.responses["/1.0.0/bin.tar.xz"] = [
            (200, archive[: len(archive) // 3], len(archive)),
            (200, archive[: len(archive) // 2], None),
        ]
        result = self.install()
        self.assertEqual(self.requests.count("/versions/1.0.0.toml"), 2)
        self.assertEqual(self.requests.count("/1.0.0/bin.tar.xz"), 3)
        self.assertEqual(result.stderr.count("retrying in"), 3)
        self.assertIn("Incomplete archive", result.stderr)
        self.assertEqual(self.proxy("--version").stdout.strip(), "1.0.0")
        self.assertEqual(
            (
                self.home / "downloads" / (hashlib.sha256(archive).hexdigest() + ".tar.xz")
            ).read_bytes(),
            archive,
        )
        self.assert_download_cache_clean()

    def test_connection_closed_before_response_is_retried(self):
        self.responses["/versions/1.0.0.toml"] = [(None, b"", None)]
        result = self.install()
        self.assertEqual(self.requests.count("/versions/1.0.0.toml"), 2)
        self.assertIn("retrying in 1s", result.stderr)
        self.assertEqual(self.proxy("--version").stdout.strip(), "1.0.0")

    def test_permanent_http_errors_are_not_retried(self):
        for path in ("/versions/1.0.0.toml", "/1.0.0/sources.tar.xz"):
            for status in (403, 404):
                with self.subTest(path=path, status=status):
                    count = self.requests.count(path)
                    self.responses[path] = [(status, b"unavailable", None)]
                    result = self.cli("toolchain", "install", "1.0.0", "--skip-docs", success=False)
                    self.assertEqual(self.requests.count(path), count + 1)
                    self.assertIn(f"http status: {status}", result.stderr)
                    self.assertNotIn("retrying", result.stderr)
                    self.assertFalse(self.installed().exists())
                    self.assertFalse((self.home / "settings.toml").exists())
                    self.assert_download_cache_clean()

    def test_checksum_failure_is_not_retried_or_cached(self):
        path = self.site / "1.0.0/sources.tar.xz"
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        result = self.cli("toolchain", "install", "1.0.0", "--skip-docs", success=False)
        self.assertIn("SHA-256 mismatch", result.stderr)
        self.assertNotIn("retrying", result.stderr)
        self.assertEqual(self.requests.count("/1.0.0/sources.tar.xz"), 1)
        self.assertFalse(self.installed().exists())
        self.assertFalse((self.home / "settings.toml").exists())
        self.assert_download_cache_clean()
        path.write_bytes(original)
        self.install()
        self.assertEqual(self.requests.count("/1.0.0/sources.tar.xz"), 2)
        self.assertEqual(self.requests.count("/1.0.0/bin.tar.xz"), 1)

    def test_local_downloads_do_not_retry(self):
        self.install("1.0.0", "--manifest", str(self.site / "versions/1.0.0.toml"))
        (self.site / "2.0.0/sources.tar.xz").write_bytes(b"incomplete local archive")
        result = self.cli(
            "toolchain",
            "install",
            "2.0.0",
            "--skip-docs",
            "--manifest",
            str(self.site / "versions/2.0.0.toml"),
            success=False,
        )
        self.assertIn("Incomplete archive", result.stderr)
        self.assertNotIn("retrying", result.stderr)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.default(), "1.0.0")
        self.assertFalse(self.installed("2.0.0").exists())
        self.assert_download_cache_clean()

    def test_cache_write_failure_does_not_retry_download(self):
        manifest = tomllib.loads((self.site / "versions/1.0.0.toml").read_text())
        archive = manifest["archives"]["base-" + DEFAULT]
        blocked = self.home / "downloads" / (archive["sha256"] + ".tar.xz")
        blocked.mkdir(parents=True)
        result = self.cli("toolchain", "install", "1.0.0", "--skip-docs", success=False)
        self.assertNotIn("retrying", result.stderr)
        self.assertEqual(self.requests.count(f"/1.0.0/base-{DEFAULT}.tar.xz"), 1)
        self.assertFalse(self.installed().exists())
        self.assertFalse((self.home / "settings.toml").exists())
        blocked.rmdir()
        self.assert_download_cache_clean()

    def test_redirected_output_has_plain_download_messages(self):
        result = subprocess.run(
            [str(self.binary), "toolchain", "install", "1.0.0", "--skip-docs"],
            env={**self.environment, "TERM": "xterm"},
            cwd=self.root,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(b"Downloading http://", result.stderr)
        self.assertIn(b"Downloaded ", result.stderr)
        self.assertNotIn(b"Downloading", result.stdout)
        self.assertNotIn(b"\r", result.stderr)
        self.assertNotIn(b"\x1b", result.stderr)
        self.assertNotIn(b"%", result.stderr)

    @unittest.skipIf(WINDOWS, "requires a Unix pseudo-terminal")
    def test_terminal_progress_resets_on_retry_and_completes(self):
        archive = (self.site / "1.0.0/bin.tar.xz").read_bytes()
        self.responses["/1.0.0/bin.tar.xz"] = [(200, archive[: len(archive) // 2], len(archive))]
        stdout, stderr = self.terminal_install("1.0.0")
        self.assertIn("\r  [                    ]   0%", stderr)
        self.assertIn("[====================] 100%", stderr)
        self.assertRegex(stderr, r"\d+\.\d+ (?:B|KiB|MiB)/s")
        self.assertNotIn(b"%", stdout)
        before_retry, after_retry = stderr.split("retrying in 1s", 1)
        self.assertNotIn("100%", before_retry.split("/1.0.0/bin.tar.xz (", 1)[1])
        self.assertRegex(after_retry, r"^\r?\n\r  \[ {20}\]   0%")
        self.assertIn("[====================] 100%", after_retry)
        self.assertEqual(self.requests.count("/1.0.0/bin.tar.xz"), 2)

    @unittest.skipIf(WINDOWS, "requires a Unix pseudo-terminal")
    def test_dumb_terminal_uses_plain_download_messages(self):
        _, stderr = self.terminal_install("1.0.0", term="dumb")
        self.assertIn("Downloaded ", stderr)
        self.assertNotIn("%", stderr)
        self.assertNotIn("\x1b", stderr)

    def test_bad_archive_paths_and_component_overlap_do_not_activate(self):
        for name in ("../outside.txt", "VERSION"):
            with self.subTest(name=name):
                archive = self.archive("2.0.0", "sources", {name: b"invalid component file"})
                path = self.site / "versions/2.0.0.toml"
                original = path.read_text()
                manifest = tomllib.loads(original)
                old = manifest["archives"]["sources"]
                updated = original.replace(old["sha256"], archive["sha256"]).replace(
                    f"size = {old['size']}", f"size = {archive['size']}"
                )
                path.write_text(updated)
                self.cli("toolchain", "install", "2.0.0", "--skip-docs", success=False)
                self.assertFalse(self.installed("2.0.0").exists())
                self.assertFalse((self.home / "settings.toml").exists())
                self.assertEqual(list((self.home / "tmp").iterdir()), [])

    def test_concurrent_install_downloads_each_component_once(self):
        command = [str(self.binary), "toolchain", "install", "1.0.0", "--skip-docs"]
        first = subprocess.Popen(
            command,
            env=self.environment,
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        second = subprocess.Popen(
            command,
            env=self.environment,
            cwd=self.root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        for process in (first, second):
            output, errors = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, output + errors)
        for component in ("bin", "sources", "tools", "base-" + DEFAULT):
            self.assertEqual(self.requests.count(f"/1.0.0/{component}.tar.xz"), 1)
        self.assertEqual(self.proxy("--version").stdout.strip(), "1.0.0")

    def test_existing_package_cache_and_custom_commands_are_preserved(self):
        for name in ("packages/cached/Cone.toml", "commands/custom-command", "local-notes.txt"):
            path = self.home / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("user data")
        self.install()
        for name in ("packages/cached/Cone.toml", "commands/custom-command", "local-notes.txt"):
            self.assertEqual((self.home / name).read_text(), "user data")

    @unittest.skipIf(WINDOWS, "covered by the native host's MinGW target test")
    def test_mingw_target_automatically_installs_native(self):
        self.cli(
            "--host",
            "x86_64-pc-windows-gnullvm",
            "toolchain",
            "install",
            "1.0.0",
            "--target",
            MINGW,
            "--skip-docs",
        )
        root = self.installed(host="x86_64-pc-windows-gnullvm")
        self.assertEqual((root / "lib" / MINGW / "toolchain/crt.o").read_bytes(), b"CRT input")
        self.assertTrue(any(("native-" + MINGW) in path for path in self.requests))


if __name__ == "__main__":
    unittest.main()
