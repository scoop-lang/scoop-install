use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::process::Command;

use anyhow::{Context, Result, ensure};
use semver::Version;
use serde::Deserialize;

use crate::distribution::{download, text};
use crate::model::Archive;
use crate::store::{MANAGER, Store, host, lock};

// Only the executable we just installed consumes this marker. Toolchain commands
// can inherit the environment without skipping their own installer checks.
pub(crate) const RESUMED_EXE: &str = "SCOOP_INSTALL_SELF_UPDATE_EXE";

#[derive(Deserialize)]
struct LatestInstaller {
    schema: u32,
    version: String,
    installers: BTreeMap<String, Archive>,
}

impl Store {
    pub(crate) fn resume_self_update(&self) -> Result<bool> {
        let Some(expected) = std::env::var_os(RESUMED_EXE) else {
            return Ok(false);
        };
        let executable = std::env::current_exe()?.canonicalize()?;
        if Path::new(&expected) != executable {
            return Ok(false);
        }
        self.refresh_manager(&executable)?;
        Ok(true)
    }

    pub(crate) fn self_update(&self) -> Result<Option<i32>> {
        let guard = lock(&self.home.join("locks/self-update.lock"))?;
        #[cfg(windows)]
        self.clean_obsolete_installers()?;
        let url = self.server_url()?.join("installers/latest.toml")?;
        eprintln!(
            "Checking for scoop-install updates (current {})",
            env!("CARGO_PKG_VERSION")
        );
        let latest = (|| -> Result<(LatestInstaller, Version)> {
            let latest: LatestInstaller = toml::from_str(&text(&url)?)
                .with_context(|| format!("Parse installer manifest {url}"))?;
            ensure!(
                latest.schema == 1,
                "Unsupported installer manifest schema: {}",
                latest.schema
            );
            let version = Version::parse(&latest.version).context("Invalid installer version")?;
            Ok((latest, version))
        })();
        let (latest, version) = match latest {
            Ok(latest) => latest,
            Err(error) => {
                // Older mirrors do not have an installer index. Keep their
                // existing toolchain update behavior, including offline manifests.
                eprintln!(
                    "Could not check for scoop-install updates: {error:#}; continuing toolchain update"
                );
                return Ok(None);
            }
        };
        let current = Version::parse(env!("CARGO_PKG_VERSION"))?;
        if !version.cmp_precedence(&current).is_gt() {
            eprintln!("scoop-install {} is up to date", env!("CARGO_PKG_VERSION"));
            return Ok(None);
        }
        // --host and SCOOP_INSTALL_HOST select a toolchain host, not the
        // architecture of this running installer.
        let native_host = host()?;
        let Some(archive) = latest.installers.get(&native_host) else {
            eprintln!(
                "No scoop-install {version} binary is published for {native_host}; continuing toolchain update"
            );
            return Ok(None);
        };
        validate_archive(&version, &native_host, archive)?;
        let executable = std::env::current_exe()?.canonicalize()?;
        let temporary = tempfile::Builder::new()
            .prefix("self-update-")
            .tempdir_in(self.home.join("tmp"))?;
        let staged = temporary.path().join(MANAGER);
        eprintln!("Updating scoop-install {current} -> {version}");
        download(&url.join(&archive.path)?, archive, &staged)?;
        fs::set_permissions(&staged, executable.metadata()?.permissions())?;
        let output = Command::new(&staged)
            .arg("--version")
            .output()
            .context("Check downloaded scoop-install executable")?;
        ensure!(
            output.status.success()
                && String::from_utf8_lossy(&output.stdout).trim()
                    == format!("scoop-install {version}"),
            "Downloaded installer does not report scoop-install {version}: {}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr),
        );
        #[cfg(windows)]
        let backup = {
            let backup = temporary.path().join("previous.exe");
            fs::copy(&executable, &backup)?;
            backup
        };
        if let Err(error) = self_replace::self_replace(&staged) {
            #[cfg(windows)]
            if !executable.is_file()
                && let Err(restore) = fs::copy(&backup, &executable)
            {
                let saved = temporary.keep();
                return Err(restore).with_context(|| format!(
                    "Restore {} after replacement failed ({error}); previous installer saved in {}",
                    executable.display(), saved.display(),
                ));
            }
            return Err(error).with_context(|| format!("Replace {}", executable.display()));
        }
        // exec does not run destructors on Unix. Clean the download and release
        // the lock before the new installer synchronizes its managed launchers.
        drop(temporary);
        drop(guard);
        eprintln!("Updated scoop-install to {version}; continuing toolchain update");
        self.restart_update(&executable).map(Some)
    }

    fn restart_update(&self, executable: &Path) -> Result<i32> {
        let mut command = Command::new(executable);
        command
            .args(std::env::args_os().skip(1))
            .env(RESUMED_EXE, executable)
            .env("SCOOP_HOME", &self.home)
            .env("SCOOP_INSTALL_HOST", &self.host)
            .env("SCOOP_DIST_SERVER", &self.server);
        #[cfg(unix)]
        {
            use std::os::unix::process::CommandExt;
            Err(command.exec()).context("Continue update with the new scoop-install")
        }
        #[cfg(windows)]
        {
            Ok(command
                .status()
                .context("Continue update with the new scoop-install")?
                .code()
                .unwrap_or(1))
        }
    }

    fn refresh_manager(&self, executable: &Path) -> Result<()> {
        let _guard = lock(&self.home.join("locks/self-update.lock"))?;
        let bin = self.home.join("bin");
        let manager = bin.join(MANAGER);
        if !manager.is_file() {
            return Ok(());
        }
        if manager.canonicalize()? != executable {
            let staged = tempfile::NamedTempFile::new_in(&bin)?;
            fs::copy(executable, staged.path())?;
            self.replace_managed(staged, &manager)?;
        }
        #[cfg(windows)]
        {
            self.clean_obsolete_installers()?;
            // Windows proxies are hard links (or copies). Replacing the manager
            // does not update their contents, unlike Unix symlinks.
            // Only refresh commands exported by installed toolchains. Other
            // scoop-* executables in the user's bin directory are not ours.
            let mut proxies = std::collections::BTreeSet::new();
            let native_host = host()?;
            for state in self
                .list()?
                .into_iter()
                .filter(|state| state.host == native_host)
            {
                let root = self
                    .home
                    .join("toolchains")
                    .join(format!("{}-{}", state.manifest.version, state.host));
                for entry in fs::read_dir(root.join("bin"))? {
                    let name = entry?.file_name();
                    if crate::selection::is_proxy(&name) {
                        proxies.insert(name);
                    }
                }
            }
            for name in proxies {
                let destination = bin.join(name);
                if !destination.is_file() {
                    continue;
                }
                let staged = tempfile::NamedTempFile::new_in(&bin)?;
                let staged = staged.into_temp_path();
                fs::remove_file(&staged)?;
                if fs::hard_link(&manager, &staged).is_err() {
                    fs::copy(&manager, &staged)?;
                }
                self.replace_managed_path(staged, &destination)?;
            }
        }
        let notices = self
            .home
            .join("share/licenses/scoop-install/THIRD-PARTY.txt");
        let parent = notices.parent().context("License directory is missing")?;
        fs::create_dir_all(parent)?;
        let staged = tempfile::NamedTempFile::new_in(parent)?;
        fs::write(staged.path(), include_str!("../licenses/THIRD-PARTY.txt"))?;
        staged.persist(notices).map_err(|error| error.error)?;
        Ok(())
    }

    fn replace_managed(&self, staged: tempfile::NamedTempFile, path: &Path) -> Result<()> {
        #[cfg(unix)]
        staged.persist(path).map_err(|error| error.error)?;
        #[cfg(windows)]
        self.replace_managed_path(staged.into_temp_path(), path)?;
        Ok(())
    }

    #[cfg(windows)]
    fn replace_managed_path(&self, staged: tempfile::TempPath, path: &Path) -> Result<()> {
        // Old hard links may still be mapped by the parent installer or a tool
        // proxy. Rename them out of the way and clean them on the next update.
        let obsolete = self.home.join("tmp/self-update-obsolete");
        fs::create_dir_all(&obsolete)?;
        let backup = tempfile::NamedTempFile::new_in(&obsolete)?.into_temp_path();
        fs::rename(path, &backup)?;
        if let Err(error) = staged.persist(path) {
            fs::rename(&backup, path)
                .context("Restore managed installer after replacement failed")?;
            return Err(error.error).with_context(|| format!("Replace {}", path.display()));
        }
        if fs::remove_file(&backup).is_err() {
            backup.keep().map_err(|error| error.error)?;
        }
        self.clean_obsolete_installers()
    }

    #[cfg(windows)]
    fn clean_obsolete_installers(&self) -> Result<()> {
        let obsolete = self.home.join("tmp/self-update-obsolete");
        if obsolete.is_dir() {
            for entry in fs::read_dir(&obsolete)? {
                let _ = fs::remove_file(entry?.path());
            }
            let _ = fs::remove_dir(obsolete);
        }
        Ok(())
    }
}

fn validate_archive(version: &Version, host: &str, archive: &Archive) -> Result<()> {
    let extension = if host.ends_with("-windows-gnullvm") {
        ".exe"
    } else {
        ""
    };
    ensure!(
        archive.path == format!("{version}/scoop-install-{host}{extension}"),
        "Invalid installer path for {host}: {}",
        archive.path,
    );
    ensure!(archive.size > 0, "Installer binary is empty");
    ensure!(
        archive.sha256.len() == 64 && archive.sha256.bytes().all(|byte| byte.is_ascii_hexdigit()),
        "Invalid installer SHA-256",
    );
    Ok(())
}
