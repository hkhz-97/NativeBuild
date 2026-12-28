use super::{check_database, validate_name, Directory, Volume};
use crate::{core::scheduler::resource_key, workspace, R};
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};

#[derive(clap::Args)]
pub(crate) struct StorageArgs {
    /// Mount an existing NativeBuild volume read-write at /data. Requires scheduling
    #[arg(long, requires = "data_format", value_name = "NAME")]
    volume: Option<String>,
    /// Expected format of the named volume
    #[arg(long, requires = "volume")]
    data_format: Option<String>,
    /// Bind one checkout subdirectory read-only at /source
    #[arg(long, value_name = "RELATIVE_DIR")]
    source: Option<String>,
}

#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Source {
    relative: String,
    directory: Directory,
}

#[derive(Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub(in crate::runtime) struct Mounts {
    volume: Option<Volume>,
    source: Option<Source>,
}

/// Volume data lives in one checkout, so its reservation does too.
pub(in crate::runtime) fn volume_key(checkout: &str, name: &str) -> String {
    resource_key("volume", format!("{checkout}:{name}"))
}

/// Earlier releases reserved the bare name for the whole Mac. Saved services keep that key.
pub(in crate::runtime) fn legacy_volume_key(name: &str) -> String {
    resource_key("volume", name)
}

fn relative(value: &str) -> R<()> {
    if value.is_empty()
        || value.len() > 1024
        || value.contains(':')
        || value.contains('\\')
        || value.chars().any(char::is_control)
        || value
            .split('/')
            .any(|part| part.is_empty() || part.starts_with('.'))
    {
        return Err(
            "Use a relative source subdirectory without hidden or parent components".into(),
        );
    }
    Ok(())
}

fn source_dir(project: &Path, value: &str) -> R<Directory> {
    relative(value)?;
    let mut path = project.to_owned();
    for component in value.split('/') {
        path.push(component);
        if !path.symlink_metadata()?.is_dir() {
            return Err("Expected real source directories".into());
        }
    }
    let home = crate::state_dir()?;
    let state = if home.try_exists()? {
        home.canonicalize()?
    } else {
        home
    };
    if state.starts_with(&path) || path.starts_with(&state) {
        return Err("The source must not overlap NativeBuild state".into());
    }
    Directory::read(&path, false)
}

impl StorageArgs {
    pub(in crate::runtime) fn stack(
        volume: Option<(String, String)>,
        source: Option<String>,
    ) -> Self {
        let (volume, data_format) = volume.unzip();
        Self {
            volume,
            data_format,
            source,
        }
    }

    pub(in crate::runtime) fn requested(&self) -> bool {
        self.volume.is_some() || self.source.is_some()
    }

    pub(in crate::runtime) fn plan(&self, project: &Path) -> R<Mounts> {
        if !self.requested() {
            return Ok(Mounts::default());
        }
        let project = project.canonicalize()?;
        let volume = if let Some(name) = &self.volume {
            let item = Volume::load(&workspace::project_id(&project)?, name)?;
            if self.data_format.as_ref() != Some(&item.data_format) {
                return Err("Volume data format mismatch".into());
            }
            check_database(&item.path()?, &item.data_format)?;
            Some(item)
        } else {
            None
        };
        let source = self
            .source
            .as_ref()
            .map(|name| -> R<Source> {
                Ok(Source {
                    relative: name.clone(),
                    directory: source_dir(&project, name)?,
                })
            })
            .transpose()?;
        let mounts = Mounts { volume, source };
        mounts.bindings(&project)?;
        Ok(mounts)
    }
}

struct Bind {
    path: String,
    destination: &'static str,
    mode: &'static str,
}

impl Bind {
    fn new(path: PathBuf, destination: &'static str, mode: &'static str) -> R<Self> {
        let path = path
            .to_str()
            .filter(|s| s.starts_with('/') && !s.contains(':') && !s.chars().any(char::is_control))
            .ok_or("Unsupported Apple mount path")?
            .to_owned();
        Ok(Self {
            path,
            destination,
            mode,
        })
    }
}

impl Mounts {
    pub(in crate::runtime) fn empty(&self) -> bool {
        self.volume.is_none() && self.source.is_none()
    }

    pub(in crate::runtime) fn name(&self) -> Option<&str> {
        self.volume.as_ref().map(|v| v.name.as_str())
    }

    pub(in crate::runtime) fn key(&self) -> Option<String> {
        self.volume
            .as_ref()
            .map(|volume| volume_key(&volume.project, &volume.name))
    }

    pub(in crate::runtime) fn validate(&self, checkout: &str, keys: &[String]) -> R<()> {
        if let Some(volume) = &self.volume {
            volume.validate(checkout)?;
            if !keys.contains(&volume_key(checkout, &volume.name))
                && !keys.contains(&legacy_volume_key(&volume.name))
            {
                return Err("Missing volume reservation".into());
            }
        }
        if let Some(source) = &self.source {
            relative(&source.relative)?;
        }
        Ok(())
    }

    pub(in crate::runtime) fn recheck(&self, project: &Path) -> R<()> {
        if let Some(volume) = &self.volume {
            let actual = Volume::load(&workspace::project_id(project)?, &volume.name)?;
            if actual != *volume {
                return Err("Approved volume changed".into());
            }
            check_database(&actual.path()?, &actual.data_format)?;
        }
        if let Some(source) = &self.source {
            if source_dir(project, &source.relative)? != source.directory {
                return Err("Approved source directory changed".into());
            }
        }
        Ok(())
    }

    pub(in crate::runtime) fn profile(&self, profile: &mut Value) {
        if let Some(volume) = &self.volume {
            profile["tmpfs"] = json!(["/tmp"]);
            profile["host_mounts"].as_array_mut().unwrap().push(json!({
                "volume":volume,"destination":"/data","mode":"rw"
            }));
        }
        if let Some(source) = &self.source {
            profile["host_mounts"].as_array_mut().unwrap().push(json!({
                "source":source,"destination":"/source","mode":"ro"
            }));
        }
    }

    fn bindings(&self, project: &Path) -> R<Vec<Bind>> {
        let mut result = Vec::new();
        if let Some(volume) = &self.volume {
            validate_name(&volume.name)?;
            result.push(Bind::new(volume.path()?, "/data", "rw")?);
        }
        if let Some(source) = &self.source {
            relative(&source.relative)?;
            result.push(Bind::new(project.join(&source.relative), "/source", "ro")?);
        }
        Ok(result)
    }

    pub(in crate::runtime) fn args(&self, project: &Path) -> R<Vec<String>> {
        let mut args = vec!["--tmpfs".into(), "/tmp:rw,mode=1777".into()];
        if self.volume.is_none() {
            args.extend(["--tmpfs".into(), "/data:rw,mode=1777".into()]);
        }
        for bind in self.bindings(project)? {
            args.extend([
                "--volume".into(),
                format!("{}:{}:{}", bind.path, bind.destination, bind.mode),
            ]);
        }
        Ok(args)
    }

    pub(in crate::runtime) fn verify(&self, config: &Value, project: &Path) -> R<()> {
        let actual = config["mounts"]
            .as_array()
            .ok_or("Missing service mounts")?;
        let binds = self.bindings(project)?;
        let tmpfs: &[&str] = if self.volume.is_some() {
            &["/tmp"]
        } else {
            &["/tmp", "/data"]
        };
        let temporary = tmpfs.iter().all(|target| {
            actual.iter().any(|m| {
                m["destination"] == *target
                    && m["type"] == json!({"tmpfs":{}})
                    && (m["source"] == "tmpfs" || m["source"] == "")
                    && m["options"] == json!(["rw", "mode=1777"])
            })
        });
        let bound = binds.iter().all(|bind| {
            actual.contains(&json!({
                "type":{"virtiofs":{}}, "source":bind.path,
                "destination":bind.destination, "options":[bind.mode]
            }))
        });
        if actual.len() != tmpfs.len() + binds.len() || !temporary || !bound {
            return Err(
                "Guest mounts differ from the approved sources, destinations or access modes"
                    .into(),
            );
        }
        Ok(())
    }
}
