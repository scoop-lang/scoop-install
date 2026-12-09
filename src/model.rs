use std::collections::{BTreeMap, BTreeSet};

use anyhow::{Result, bail, ensure};
use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Archive {
    pub path: String,
    pub size: u64,
    pub sha256: String,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Host {
    #[serde(rename = "default-target")]
    pub default_target: String,
    pub targets: Vec<String>,
    #[serde(alias = "toolchain")]
    pub bin: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub ios: Option<Vec<String>>,
    #[serde(default)]
    pub requirements: BTreeMap<String, String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Target {
    #[serde(alias = "target")]
    pub base: String,
    #[serde(default, rename = "vendor-base")]
    pub vendor_base: Vec<String>,
    #[serde(default, rename = "vendor-gui")]
    pub vendor_gui: Vec<String>,
    pub gui: Option<String>,
    pub native: Option<String>,
    #[serde(default)]
    pub requirements: BTreeMap<String, String>,
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct Manifest {
    pub schema: u32,
    pub release: String,
    pub version: String,
    pub revision: String,
    pub sources: Option<String>,
    pub tools: Option<String>,
    pub tooling: Option<String>,
    #[serde(rename = "vendor-llvm")]
    pub vendor_llvm: Option<String>,
    pub hosts: BTreeMap<String, Host>,
    pub targets: BTreeMap<String, Target>,
    pub archives: BTreeMap<String, Archive>,
}

pub fn valid_name(value: &str) -> Result<()> {
    ensure!(
        value.starts_with(|c: char| c.is_ascii_alphanumeric())
            && value
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"._+-".contains(&b)),
        "Invalid version or component name: {value}"
    );
    Ok(())
}

impl Manifest {
    pub fn validate(&self) -> Result<()> {
        ensure!(
            matches!(self.schema, 2 | 3),
            "Unsupported manifest schema {}",
            self.schema
        );
        valid_name(&self.version)?;
        valid_name(&self.release)?;
        ensure!(!self.revision.is_empty(), "Manifest has no source revision");
        ensure!(!self.hosts.is_empty(), "Manifest has no hosts");
        let mut references = BTreeSet::new();
        if self.schema == 3 {
            references.insert(
                self.tooling
                    .as_deref()
                    .ok_or_else(|| anyhow::anyhow!("Missing tooling archive"))?,
            );
        } else {
            references.insert(
                self.tools
                    .as_deref()
                    .ok_or_else(|| anyhow::anyhow!("Missing tools archive"))?,
            );
            references.insert(
                self.sources
                    .as_deref()
                    .ok_or_else(|| anyhow::anyhow!("Missing sources archive"))?,
            );
        }
        references.extend(self.vendor_llvm.as_deref());
        for (name, host) in &self.hosts {
            valid_name(name)?;
            ensure!(
                host.targets.contains(&host.default_target),
                "Default target missing for {name}"
            );
            references.insert(&host.bin);
            for target in host.ios.iter().flatten() {
                ensure!(
                    host.targets.contains(target)
                        && self
                            .targets
                            .get(target)
                            .is_some_and(|t| self.schema == 3 || t.gui.is_some()),
                    "Missing iOS libraries for {target}"
                );
            }
            for target in &host.targets {
                ensure!(self.targets.contains_key(target), "Missing target {target}");
            }
        }
        for (name, target) in &self.targets {
            valid_name(name)?;
            references.insert(&target.base);
            references.extend(
                target
                    .vendor_base
                    .iter()
                    .chain(&target.vendor_gui)
                    .map(String::as_str),
            );
            references.extend(target.gui.as_deref());
            references.extend(target.native.as_deref());
        }
        for component in references {
            ensure!(
                self.archives.contains_key(component),
                "Missing archive {component}"
            );
        }
        for (name, archive) in &self.archives {
            valid_name(name)?;
            ensure!(
                archive.sha256.len() == 64 && archive.sha256.bytes().all(|b| b.is_ascii_hexdigit()),
                "Invalid SHA-256 for {name}"
            );
            ensure!(!archive.path.is_empty(), "Missing archive path for {name}");
        }
        Ok(())
    }

    pub fn host(&self, host: &str) -> Result<&Host> {
        self.hosts
            .get(host)
            .ok_or_else(|| anyhow::anyhow!("Release {} has no tools for host {host}", self.version))
    }

    pub fn target(&self, host: &str, name: &str) -> Result<&Target> {
        ensure!(
            self.host(host)?.targets.iter().any(|target| target == name),
            "Target {name} is unavailable for {host} in {}",
            self.version
        );
        Ok(&self.targets[name])
    }
}

// Older published releases embedded tools in bin and bundled both iOS targets.
pub fn upgrade_manifest(document: &mut toml::Value) -> Result<bool> {
    if document.get("schema").and_then(toml::Value::as_integer) != Some(1) {
        return Ok(false);
    }
    let table = document
        .as_table_mut()
        .ok_or_else(|| anyhow::anyhow!("Expected manifest table"))?;
    let vendor = table
        .remove("vendor")
        .ok_or_else(|| anyhow::anyhow!("Missing vendor archive"))?;
    table.insert("vendor-llvm".into(), vendor);
    table.insert(
        "tools".into(),
        table
            .get("sources")
            .cloned()
            .ok_or_else(|| anyhow::anyhow!("Missing sources archive"))?,
    );
    let targets = table
        .get_mut("targets")
        .and_then(toml::Value::as_table_mut)
        .ok_or_else(|| anyhow::anyhow!("Missing targets"))?;
    let mut ios = vec![];
    for (name, entry) in targets.iter_mut() {
        if entry.get("base").and_then(toml::Value::as_str) == Some("ios") {
            entry["gui"] = "ios".into();
            ios.push(name.clone());
        }
    }
    let hosts = table
        .get_mut("hosts")
        .and_then(toml::Value::as_table_mut)
        .ok_or_else(|| anyhow::anyhow!("Missing hosts"))?;
    for (_, entry) in hosts.iter_mut() {
        let offered = entry.get("targets").and_then(toml::Value::as_array);
        if !ios.is_empty()
            && ios.iter().all(|name| {
                offered.is_some_and(|targets| targets.iter().any(|t| t.as_str() == Some(name)))
            })
        {
            entry["ios"] = toml::Value::try_from(&ios)?;
        } else if let Some(host) = entry.as_table_mut() {
            host.remove("ios");
        }
    }
    table.insert("schema".into(), 2.into());
    Ok(true)
}

#[derive(Clone, Debug, Default, PartialEq, Deserialize, Serialize)]
#[serde(default, rename_all = "kebab-case")]
pub struct Selection {
    pub targets: BTreeSet<String>,
    pub gui: BTreeSet<String>,
    pub vendor_base: BTreeSet<String>,
    pub vendor_gui: BTreeSet<String>,
    pub vendor: bool,
    pub ios: bool,
    pub tooling: bool,
}

fn select(set: &mut BTreeSet<String>, value: &str, add: bool) {
    if add {
        set.insert(value.into());
    } else {
        set.remove(value);
    }
}

impl Selection {
    pub fn include(&mut self, other: Self) {
        self.targets.extend(other.targets);
        self.gui.extend(other.gui);
        self.vendor_base.extend(other.vendor_base);
        self.vendor_gui.extend(other.vendor_gui);
        self.vendor |= other.vendor;
        self.ios |= other.ios;
        self.tooling |= other.tooling;
    }

    fn ios_targets<'a>(&self, manifest: &'a Manifest, host: &str) -> Result<&'a [String]> {
        if self.ios {
            manifest.host(host)?.ios.as_deref().ok_or_else(|| {
                anyhow::anyhow!(
                    "Release {} has no iOS component for {host}",
                    manifest.version
                )
            })
        } else {
            Ok(&[])
        }
    }

    fn separate_ios(&mut self, manifest: &Manifest, host: &str, name: &str) -> Result<()> {
        let grouped = self.ios_targets(manifest, host)?;
        if grouped.iter().any(|target| target == name) {
            self.targets.extend(grouped.iter().cloned());
            if manifest.schema == 2 {
                self.gui.extend(grouped.iter().cloned());
            }
            self.ios = false;
        }
        Ok(())
    }

    pub fn target(&mut self, manifest: &Manifest, host: &str, name: &str, add: bool) -> Result<()> {
        manifest.target(host, name)?;
        if !add {
            self.separate_ios(manifest, host, name)?;
            self.gui.remove(name);
            self.vendor_base.remove(name);
            self.vendor_gui.remove(name);
        }
        select(&mut self.targets, name, add);
        Ok(())
    }

    pub fn component(
        &mut self,
        manifest: &Manifest,
        host: &str,
        component: &str,
        target: Option<&str>,
        add: bool,
    ) -> Result<()> {
        if manifest.schema == 3 && component != "ios" {
            ensure!(
                component == "tooling" && target.is_none(),
                "Expected tooling or ios; use target add/remove for target libraries and SDKs"
            );
            self.tooling = add;
            return Ok(());
        }
        match (component, target) {
            ("sources" | "tools", None) => {
                ensure!(add, "{component} is required and cannot be removed")
            }
            ("vendor", None) => self.vendor = add,
            ("ios", None) => {
                ensure!(
                    manifest.host(host)?.ios.is_some(),
                    "Release {} has no iOS component for {host}",
                    manifest.version
                );
                self.ios = add;
            }
            ("gui" | "vendor-base" | "vendor-gui", Some(name)) => {
                let target = manifest.target(host, name)?;
                match component {
                    "gui" => {
                        ensure!(target.gui.is_some(), "Target {name} has no GUI component");
                        if add {
                            self.targets.insert(name.into());
                        } else {
                            self.separate_ios(manifest, host, name)?;
                        }
                        select(&mut self.gui, name, add);
                    }
                    "vendor-base" => {
                        ensure!(
                            !target.vendor_base.is_empty(),
                            "Target {name} has no base source component"
                        );
                        select(&mut self.vendor_base, name, add);
                    }
                    _ => {
                        ensure!(
                            !target.vendor_gui.is_empty(),
                            "Target {name} has no GUI source component"
                        );
                        select(&mut self.vendor_gui, name, add);
                    }
                }
            }
            _ => bail!(
                "Expected tools, sources, vendor, ios, or gui/vendor-base/vendor-gui with --target"
            ),
        }
        Ok(())
    }

    pub fn archives(&self, manifest: &Manifest, host: &str) -> Result<BTreeSet<String>> {
        let mut result = BTreeSet::from([manifest.host(host)?.bin.clone()]);
        if manifest.schema == 3 {
            if self.tooling {
                result.extend(manifest.tooling.clone());
            }
            for target in self.targets.iter().chain(self.ios_targets(manifest, host)?) {
                result.insert(manifest.target(host, target)?.base.clone());
            }
            return Ok(result);
        }
        result.extend(manifest.tools.clone());
        result.extend(manifest.sources.clone());
        let ios = self.ios_targets(manifest, host)?;
        for name in self.targets.iter().chain(ios) {
            let target = manifest.target(host, name)?;
            result.insert(target.base.clone());
            result.extend(target.native.clone());
            if self.vendor {
                result.extend(target.vendor_base.iter().cloned());
            }
        }
        for name in self.gui.iter().chain(ios) {
            let target = manifest.target(host, name)?;
            result.insert(
                target
                    .gui
                    .clone()
                    .ok_or_else(|| anyhow::anyhow!("Target {name} has no GUI component"))?,
            );
            if self.vendor {
                result.extend(target.vendor_gui.iter().cloned());
            }
        }
        for (names, gui) in [(&self.vendor_base, false), (&self.vendor_gui, true)] {
            for name in names {
                let target = manifest.target(host, name)?;
                let sources = if gui {
                    &target.vendor_gui
                } else {
                    &target.vendor_base
                };
                ensure!(
                    !sources.is_empty(),
                    "Target {name} lacks selected vendor sources"
                );
                result.extend(sources.iter().cloned());
            }
        }
        if self.vendor {
            result.extend(manifest.vendor_llvm.clone());
        }
        Ok(result)
    }
}

#[derive(Clone, Debug, Deserialize, Serialize)]
pub struct State {
    pub host: String,
    pub manifest_url: String,
    pub manifest: Manifest,
    pub components: BTreeSet<String>,
    #[serde(default)]
    pub selection: Selection,
}

impl State {
    pub(crate) fn from_toml(text: &str) -> Result<Self> {
        let mut document: toml::Value = toml::from_str(text)?;
        let old = upgrade_manifest(
            document
                .get_mut("manifest")
                .ok_or_else(|| anyhow::anyhow!("Missing installed manifest"))?,
        )?;
        let mut state: Self = document.try_into()?;
        if old {
            let host = state.manifest.host(&state.host)?;
            state.selection.vendor = state
                .manifest
                .vendor_llvm
                .as_ref()
                .is_some_and(|a| state.components.contains(a));
            for name in &host.targets {
                let t = &state.manifest.targets[name];
                if host
                    .ios
                    .as_ref()
                    .is_some_and(|targets| targets.contains(name))
                {
                    state.selection.ios |= state.components.contains(&t.base);
                } else if state.components.contains(&t.base) {
                    state.selection.targets.insert(name.clone());
                    if t.gui
                        .as_ref()
                        .is_some_and(|gui| state.components.contains(gui))
                    {
                        state.selection.gui.insert(name.clone());
                    }
                }
            }
        }
        Ok(state)
    }

    pub fn targets(&self) -> Vec<String> {
        self.manifest.hosts[&self.host]
            .targets
            .iter()
            .filter(|name| self.components.contains(&self.manifest.targets[*name].base))
            .cloned()
            .collect()
    }
}
