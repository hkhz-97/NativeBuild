//! Pin the inputs that a retained Node host may have cached. Each run still
//! needs the ordinary snapshot, approval, tool and checkout checks.
use crate::{detect, incremental, workspace, R};
use std::fs;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

const VERSION: &str = "4.1.12";

#[derive(Clone, Copy, PartialEq)]
enum Profile {
    Vitest,
    Compiler,
    PrimedCompiler,
}

#[derive(PartialEq)]
pub struct Guard {
    profile: Profile,
    checkout: (u64, u64),
    modules: (u64, u64),
    identity: String,
}

fn directory(path: &Path) -> R<(u64, u64)> {
    let meta = path.symlink_metadata()?;
    if !meta.is_dir() {
        return Err("Sessions require real project and dependency directories".into());
    }
    Ok((meta.dev(), meta.ino()))
}

fn configs(root: &Path, profile: Profile, files: &mut Vec<PathBuf>) -> R<()> {
    let mut pending = vec![root.to_owned()];
    let mut remaining = 100_000usize;
    while let Some(dir) = pending.pop() {
        let nested = dir != root;
        for entry in fs::read_dir(dir)? {
            remaining = remaining.checked_sub(1).ok_or("Too many session inputs")?;
            let entry = entry?;
            let name = entry.file_name().to_string_lossy().to_ascii_lowercase();
            let is_dir = entry.file_type()?.is_dir();
            if is_dir && profile != Profile::Vitest {
                if workspace::next_directory(&name, nested) {
                    pending.push(entry.path());
                }
                continue;
            }
            if (is_dir && !workspace::next_directory(&name, nested))
                || (!is_dir && workspace::excluded_source(&name))
            {
                continue;
            }
            let test_config = super::app_vitest::test_config(&name);
            if test_config && profile == Profile::Vitest {
                return Err(
                    "Test sessions require a single project without Vitest or Vite configuration"
                        .into(),
                );
            }
            if name == "package.json"
                || name.starts_with("tsconfig.")
                || name.starts_with("jsconfig.")
                || name.starts_with("next.config.")
                || profile != Profile::Vitest
                    && (test_config
                        || name.starts_with("eslint.config.")
                        || name.ends_with(".json")
                        || name.ends_with(".jsonc"))
            {
                files.push(entry.path());
            } else if is_dir {
                pending.push(entry.path());
            }
        }
    }
    Ok(())
}

impl Guard {
    pub fn capture(root: &Path) -> R<Self> {
        Self::with_node(root, Self::node(root)?)
    }

    pub fn compiler(root: &Path) -> R<Self> {
        Self::compiler_profile(root, Profile::Compiler)
    }

    pub(crate) fn primed_compiler(root: &Path) -> R<Self> {
        let guard = Self::compiler_profile(root, Profile::PrimedCompiler)?;
        let installed = detect::manifest(&root.join("node_modules/vitest"))?;
        if installed["name"] != "vitest"
            || installed["version"] != VERSION
            || installed["exports"]["./node"]["default"] != "./dist/node.js"
        {
            return Err(
                "Vitest bytecode preparation requires a local vitest@4.1.12 Node API".into(),
            );
        }
        Ok(guard)
    }

    fn compiler_profile(root: &Path, profile: Profile) -> R<Self> {
        let guard = Self::state(root, Self::node(root)?, profile)?;
        let installed = detect::manifest(&root.join("node_modules/typescript"))?;
        if installed["name"] != "typescript" || installed["version"] != "5.9.3" {
            return Err(
                "Compiler sessions require typescript@5.9.3. Use the one-shot task instead.".into(),
            );
        }
        Ok(guard)
    }

    pub fn identity(&self) -> &str {
        &self.identity
    }

    fn node(root: &Path) -> R<PathBuf> {
        detect::tool("node", root).ok_or_else(|| "Missing trusted Node executable on PATH".into())
    }

    fn with_node(root: &Path, node: PathBuf) -> R<Self> {
        let guard = Self::state(root, node, Profile::Vitest)?;
        let manifest = detect::manifest(root)?;
        let scripts = detect::definitions(&manifest)?;
        let declared = ["dependencies", "devDependencies"]
            .into_iter()
            .find_map(|section| manifest[section]["vitest"].as_str());
        if scripts.get("test").map(String::as_str) != Some("vitest run")
            || scripts.contains_key("pretest")
            || scripts.contains_key("posttest")
            || declared != Some(VERSION)
            || ["workspaces", "vitest", "vite"]
                .iter()
                .any(|key| manifest.get(*key).is_some())
        {
            return Err(
                "Test sessions require plain vitest run, pinned vitest@4.1.12 and no workspaces"
                    .into(),
            );
        }
        let installed = detect::manifest(&root.join("node_modules/vitest"))?;
        if installed["name"] != "vitest"
            || installed["version"] != VERSION
            || installed["exports"]["./node"]["default"] != "./dist/node.js"
        {
            return Err("Test sessions require a local vitest@4.1.12 Node API".into());
        }
        Ok(guard)
    }

    pub fn check(&self, root: &Path) -> R<()> {
        self.check_with_node(root, Self::node(root)?)
    }

    fn check_with_node(&self, root: &Path, node: PathBuf) -> R<()> {
        if Self::state(root, node, self.profile)? != *self {
            return Err(match self.profile {
                Profile::Vitest => {
                    "Test session configuration or tools changed. Start a new session."
                }
                Profile::Compiler | Profile::PrimedCompiler => {
                    "Compiler session configuration or tools changed. Start a new session."
                }
            }
            .into());
        }
        Ok(())
    }

    fn state(root: &Path, node: PathBuf, profile: Profile) -> R<Self> {
        let root = root.canonicalize()?;
        let modules = root.join("node_modules");
        // Vitest can create .vite, so a change to the directory timestamp alone
        // is normal. Transitive installed packages must stay immutable.
        let checkout = directory(&root)?;
        let modules_id = directory(&modules)?;
        let mut files = vec![root.join("package-lock.json")];
        configs(&root, profile, &mut files)?;
        let tools: &[&str] = match profile {
            Profile::Vitest => &[
                "vitest/package.json",
                "vitest/vitest.mjs",
                "vitest/dist/node.js",
                "vite/package.json",
                "vite/dist/node/index.js",
            ],
            Profile::Compiler | Profile::PrimedCompiler => &[
                "typescript/package.json",
                "typescript/bin/tsc",
                "typescript/lib/typescript.js",
                "next/package.json",
                "next/dist/bin/next",
                "eslint/package.json",
                "eslint/bin/eslint.js",
                "vitest/package.json",
                "vitest/vitest.mjs",
            ],
        };
        let extra = (profile == Profile::PrimedCompiler).then_some("vitest/dist/node.js");
        for name in tools.iter().copied().chain(extra) {
            let path = modules.join(name);
            if path.canonicalize()? != path {
                return Err("Sessions require local tools without links".into());
            }
            files.push(path);
        }
        if profile == Profile::Vitest && modules.join("vitest/node_modules/vite").try_exists()? {
            return Err("Test sessions require a single top-level Vite installation".into());
        }
        let hidden = modules.join(".package-lock.json");
        match hidden.symlink_metadata() {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => (),
            Err(e) => return Err(e.into()),
            Ok(_) => files.push(hidden),
        }
        files.sort_unstable();
        for path in &files {
            let meta = path.symlink_metadata()?;
            if !meta.is_file() || meta.nlink() != 1 {
                return Err("Sessions require independent configuration and tool files".into());
            }
        }
        files.push(node);
        Ok(Self {
            profile,
            checkout,
            modules: modules_id,
            identity: incremental::tool_identity(
                &files.iter().map(|p| p.as_path()).collect::<Vec<_>>(),
            )?,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::symlink;
    use tempfile::{tempdir, TempDir};

    fn fixture() -> R<TempDir> {
        let project = tempdir()?;
        let root = project.path();
        for dir in [
            "src",
            "node_modules/vitest/dist",
            "node_modules/vite/dist/node",
        ] {
            fs::create_dir_all(root.join(dir))?;
        }
        fs::write(
            root.join("package.json"),
            include_str!("../../fixtures/quick-app/package.json"),
        )?;
        fs::write(
            root.join("node_modules/vitest/package.json"),
            r#"{"name":"vitest","version":"4.1.12","exports":{"./node":{"default":"./dist/node.js"}}}"#,
        )?;
        for name in [
            "fake-node",
            "package-lock.json",
            "tsconfig.json",
            "next.config.mjs",
            "node_modules/.package-lock.json",
            "node_modules/vitest/vitest.mjs",
            "node_modules/vitest/dist/node.js",
            "node_modules/vite/package.json",
            "node_modules/vite/dist/node/index.js",
        ] {
            fs::write(root.join(name), "{}")?;
        }
        Ok(project)
    }

    #[test]
    fn preflight_follows_route_directories_but_pins_config_and_compiler_files() -> R<()> {
        let project = fixture()?;
        let root = project.path().canonicalize()?;
        for file in [
            "typescript/package.json",
            "typescript/bin/tsc",
            "typescript/lib/typescript.js",
            "next/package.json",
            "next/dist/bin/next",
            "eslint/package.json",
            "eslint/bin/eslint.js",
        ] {
            let path = root.join("node_modules").join(file);
            fs::create_dir_all(path.parent().unwrap())?;
            fs::write(path, "")?;
        }
        let route = root.join("app/feed.json");
        fs::create_dir_all(&route)?;
        let node = root.join("fake-node");
        let capture = || Guard::state(&root, node.clone(), Profile::Compiler);
        let guard = capture()?;
        let primed = Guard::state(&root, node.clone(), Profile::PrimedCompiler)?;
        fs::write(root.join("node_modules/vitest/dist/node.js"), "export {}")?;
        assert!(primed.check_with_node(&root, node.clone()).is_err());
        fs::write(route.join("route.ts"), "export const version = 1")?;
        guard.check_with_node(&root, node.clone())?;
        fs::write(route.join("options.jsonc"), "{}")?;
        assert!(guard.check_with_node(&root, node.clone()).is_err());
        let guard = capture()?;
        let api = root.join("node_modules/typescript/lib/typescript.js");
        fs::write(&api, "different")?;
        assert!(guard.check_with_node(&root, node.clone()).is_err());
        fs::remove_file(&api)?;
        symlink(root.join("fake-node"), &api)?;
        assert!(capture().is_err());
        Ok(())
    }

    #[test]
    fn permits_source_and_cache_edits_but_rejects_configuration_changes() -> R<()> {
        let project = fixture()?;
        let root = project.path();
        let guard = Guard::with_node(root, root.join("fake-node"))?;
        fs::create_dir(root.join("node_modules/.vite"))?;
        for content in ["export default 0;", "export default 1;"] {
            fs::write(root.join("src/empty.mjs"), content)?;
            guard.check_with_node(root, root.join("fake-node"))?;
        }
        for file in [
            "vite.config.cts",
            "vitest.unit.config.mts",
            "vitest.workspace.js",
            "src/vitest.project.ts",
            "src/tsconfig.json",
            "jsconfig.json",
        ] {
            fs::write(root.join(file), "{}")?;
            assert!(
                guard.check_with_node(root, root.join("fake-node")).is_err(),
                "{file}"
            );
            fs::remove_file(root.join(file))?;
        }
        guard.check_with_node(root, root.join("fake-node"))?;
        Ok(())
    }

    #[test]
    fn checks_configuration_in_nested_source_directories_only() -> R<()> {
        let project = fixture()?;
        let root = project.path();
        let node = root.join("fake-node");
        let guard = Guard::with_node(root, node.clone())?;
        for dir in ["build", "src/node_modules", "src/.next"] {
            fs::create_dir(root.join(dir))?;
            fs::write(root.join(dir).join("vitest.config.ts"), "{}")?;
        }
        let nested = root.join("src/build");
        fs::create_dir(&nested)?;
        fs::write(nested.join("index.ts"), "export default 0;")?;
        guard.check_with_node(root, node.clone())?;

        fs::write(nested.join("tsconfig.json"), "{}")?;
        assert!(guard.check_with_node(root, node.clone()).is_err());
        Guard::with_node(root, node.clone())?;
        fs::write(nested.join("vitest.config.custom"), "{}")?;
        assert!(Guard::with_node(root, node).is_err());
        Ok(())
    }

    #[test]
    fn detects_replaced_session_inputs_and_rejects_linked_api() -> R<()> {
        let project = fixture()?;
        let root = project.path();
        for file in [
            "fake-node",
            "package-lock.json",
            "node_modules/.package-lock.json",
            "node_modules/vitest/package.json",
            "node_modules/vitest/dist/node.js",
            "tsconfig.json",
        ] {
            let guard = Guard::with_node(root, root.join("fake-node"))?;
            let target = root.join(file);
            fs::copy(&target, root.join("replacement"))?;
            fs::rename(root.join("replacement"), target)?;
            assert!(
                guard.check_with_node(root, root.join("fake-node")).is_err(),
                "{file}"
            );
        }
        let api = root.join("node_modules/vitest/dist/node.js");
        fs::rename(&api, root.join("other.js"))?;
        symlink(root.join("other.js"), api)?;
        assert!(Guard::with_node(root, root.join("fake-node")).is_err());
        Ok(())
    }

    #[test]
    fn rejects_workspaces_lifecycle_hooks_and_unpinned_versions() -> R<()> {
        let project = fixture()?;
        let root = project.path();
        for change in [
            serde_json::json!({"workspaces":["packages/*"]}),
            serde_json::json!({"scripts":{"test":"vitest run","posttest":"node cleanup.js"}}),
            serde_json::json!({"scripts":{"test":"vitest run --project unit"}}),
            serde_json::json!({"devDependencies":{"vitest":"^4.1.12"}}),
        ] {
            let mut manifest: serde_json::Value =
                serde_json::from_str(include_str!("../../fixtures/quick-app/package.json"))?;
            manifest
                .as_object_mut()
                .unwrap()
                .extend(change.as_object().unwrap().clone());
            fs::write(root.join("package.json"), manifest.to_string())?;
            assert!(Guard::with_node(root, root.join("fake-node")).is_err());
        }
        Ok(())
    }
}
