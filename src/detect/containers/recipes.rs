//! Static hints only. Do not resolve interpolation, aliases, includes or host paths.
use super::{identifier, Route, Task};
use crate::R;
use std::path::{Component, Path};

fn scalar(value: &str) -> &str {
    value.trim().trim_matches(['\'', '"'])
}

fn dynamic(value: &str) -> bool {
    value.contains(['$', '{', '}', '\u{60}', '%'])
}

impl Task {
    pub(super) fn local(&mut self, value: &str) -> R<bool> {
        let path = scalar(value);
        if path.is_empty()
            || path == "-"
            || dynamic(path)
            || path.contains(['*', '?', '['])
            || path.contains("://")
        {
            self.blockers.insert("unreviewed_input");
            return Ok(false);
        }
        if Path::new(path)
            .components()
            .any(|p| matches!(p, Component::RootDir | Component::ParentDir))
            || path.starts_with('~')
            || path.contains('\\')
            || path.as_bytes().get(1) == Some(&b':')
        {
            return Err("Dependency path outside the approved context".into());
        }
        Ok(true)
    }

    fn mount_source(&mut self, value: &str) -> R<()> {
        if matches!(scalar(value), "/var/run/docker.sock" | "/run/docker.sock") {
            self.blockers.insert("docker_socket");
        } else {
            self.local(value)?;
        }
        Ok(())
    }

    fn mount_options(&mut self, value: &str, default: &str) -> R<()> {
        if dynamic(value) {
            self.blockers.insert("unknown_mount");
            return Ok(());
        }
        let mut kind = default;
        for item in scalar(value).split(',') {
            match item.trim().split_once('=') {
                Some(("type", name)) => kind = name,
                Some(("source" | "src", source)) => self.mount_source(source)?,
                _ => (),
            }
        }
        self.mount_type(kind);
        Ok(())
    }
    fn target(&mut self, raw: &str) {
        let name = scalar(raw);
        if identifier(name) {
            self.targets.insert(name.to_owned());
        } else {
            self.blockers.insert("unknown_target");
        }
    }
    pub(super) fn platform(&mut self, raw: &str) {
        if dynamic(raw) {
            self.blockers.insert("unknown_platform");
            return;
        }
        for platform in raw.split(',').map(scalar) {
            if platform.len() < 96
                && platform.split('/').count() >= 2
                && platform.split('/').all(identifier)
            {
                self.platforms.insert(platform.to_owned());
            } else {
                self.blockers.insert("unknown_platform");
            }
        }
    }
    fn image(&mut self, raw: &str) {
        let image = scalar(raw);
        if image == "scratch" || self.targets.contains(image) {
            return;
        }
        let repository = image.split_once('@').map_or(image, |(name, _)| name);
        if image.len() > 300
            || repository.contains("//")
            || !repository.split('/').all(identifier)
            || image.split_once('@').is_some_and(|(_, digest)| {
                !digest
                    .strip_prefix("sha256:")
                    .is_some_and(|d| d.len() == 64 && d.bytes().all(|c| c.is_ascii_hexdigit()))
            })
        {
            self.blockers.insert("unknown_image");
            return;
        }
        if repository
            .split_once('/')
            .is_some_and(|(host, _)| host.contains(['.', ':']) || host == "localhost")
        {
            self.blockers.insert("private_registry");
        }
        self.blockers.insert("registry_access_unknown");
        self.images.insert(image.into());
    }
    fn port(&mut self, raw: &str) {
        let port = scalar(raw);
        let number = port.split_once('/').map_or(port, |(n, _)| n);
        if port.len() < 64
            && port
                .bytes()
                .all(|c| c.is_ascii_digit() || b".:-/udptcs".contains(&c))
            && number
                .rsplit(':')
                .next()
                .is_some_and(|p| p.parse::<u16>().is_ok())
        {
            self.ports.insert(port.into());
        } else {
            self.blockers.insert("unknown_port");
        }
    }
    fn mount(&mut self, kind: &'static str) {
        self.mounts.insert(kind);
        if matches!(kind, "bind" | "volume" | "anonymous") {
            self.persistent_data.insert(kind);
        }
    }
    fn mount_type(&mut self, kind: &str) {
        match scalar(kind) {
            "bind" => self.mount("bind"),
            "volume" => self.mount("volume"),
            "secret" => self.mount("secret"),
            "ssh" => self.mount("ssh"),
            "cache" => self.mount("cache"),
            "tmpfs" => self.mount("tmpfs"),
            _ => {
                self.blockers.insert("unknown_mount");
            }
        }
    }

    pub(super) fn command_options(&mut self, line: &str) -> R<()> {
        let mut words = line.split_ascii_whitespace();
        let Some(tool) = words.find(|word| matches!(scalar(word), "docker" | "docker-compose"))
        else {
            self.blockers.insert("unknown_arguments");
            return Ok(());
        };
        let mut op = if scalar(tool) == "docker-compose" {
            Some("compose")
        } else {
            words.next()
        };
        if matches!(op, Some("buildx" | "image")) {
            op = words.next();
        }
        let op = match op {
            Some(op @ ("run" | "create" | "pull" | "build" | "compose")) => op,
            _ => {
                self.blockers.insert("unknown_arguments");
                return Ok(());
            }
        };
        let mut positional = true;
        while let Some(arg) = words.next() {
            if !arg.starts_with('-') {
                if positional {
                    match op {
                        "build" => {
                            self.local(arg)?;
                        }
                        "compose" => (),
                        _ => self.image(arg),
                    }
                }
                break;
            }
            if matches!(
                arg,
                "--rm" | "-d" | "--detach" | "--no-cache" | "--pull" | "--load" | "--push"
            ) {
                continue;
            }
            let (flag, value) =
                if let Some(value) = arg.strip_prefix("-f").filter(|s| !s.is_empty()) {
                    ("-f", value.trim_start_matches('='))
                } else {
                    arg.split_once('=')
                        .unwrap_or_else(|| (arg, words.next().unwrap_or_default()))
                };
            if dynamic(value) {
                self.blockers.insert("unknown_arguments");
                break;
            }
            match flag {
                "-f" | "--file" | "--project-directory" | "--env-file" => {
                    self.local(value)?;
                }
                "--platform" => self.platform(value),
                "--target" => self.target(value),
                "-p" if op == "compose" => (),
                "-p" | "--publish" | "--expose" => self.port(value),
                "-v" | "--volume" => self.compose_value("volumes", value)?,
                "--mount" => self.mount_options(value, "volume")?,
                "-t" | "--tag" | "--build-arg" | "--name" | "--project-name" => (),
                _ => {
                    self.blockers.insert("unknown_arguments");
                    positional = false;
                }
            }
        }
        Ok(())
    }

    fn compose_value(&mut self, key: &str, value: &str) -> R<()> {
        if value.is_empty() {
            return Ok(());
        }
        if dynamic(value) {
            self.blockers.insert("dynamic_unknown");
            return Ok(());
        }
        match key {
            "platform" => self.platform(value),
            "image" => self.image(value),
            "target" => self.target(value),
            "context" | "build" | "dockerfile" | "env_file" => {
                self.local(value)?;
                self.blockers.insert("unreviewed_input");
            }
            "ports" | "expose" => {
                for p in value.trim_matches(['[', ']']).split(',') {
                    self.port(p)
                }
            }
            "volumes" => {
                for mount in value.trim_matches(['[', ']']).split(',').map(scalar) {
                    if let Some((source, _)) = mount.split_once(':') {
                        if source.starts_with(['.', '/', '~']) || source.contains('/') {
                            self.mount_source(source)?;
                            self.mount("bind");
                        } else {
                            self.mount("volume");
                        }
                    } else {
                        self.mount("anonymous");
                    }
                }
            }
            "tmpfs" => self.mount("tmpfs"),
            _ => (),
        }
        Ok(())
    }
}

pub(super) fn dockerfile(path: &str, name: &str, text: &str) -> R<Task> {
    let mut task = Task::new("dockerfile", path, name, Route::Builder);
    task.blockers.insert("unreviewed_builder");
    let mut stage = 0;
    for line in text.lines().map(str::trim).filter(|s| !s.starts_with('#')) {
        task.observe(line);
        let mut words = line.split_ascii_whitespace();
        let Some(op) = words.next() else { continue };
        match op.to_ascii_uppercase().as_str() {
            "FROM" => {
                let mut args = words.filter(|w| {
                    if let Some(platform) = w.strip_prefix("--platform=") {
                        task.platform(platform)
                    }
                    !w.starts_with("--")
                });
                let base = args.next();
                let alias = args.nth(1);
                if let Some(base) = base {
                    task.image(base);
                }
                if let Some(alias) = alias {
                    task.target(alias)
                } else {
                    task.target(&stage.to_string())
                }
                stage += 1;
            }
            "COPY" | "ADD" => {
                let args: Vec<_> = words.collect();
                if let Some(stage) = args.iter().find_map(|s| s.strip_prefix("--from=")) {
                    if stage.parse::<u32>().is_err() {
                        task.image(stage);
                    }
                } else if let Some((_, rest)) = line.split_once('[') {
                    if let Ok(paths) = serde_json::from_str::<Vec<String>>(&format!("[{rest}")) {
                        for path in paths.iter().take(paths.len().saturating_sub(1)) {
                            task.local(path)?;
                        }
                    } else {
                        task.blockers.insert("unreviewed_input");
                    }
                } else {
                    for source in args
                        .iter()
                        .take(args.len().saturating_sub(1))
                        .filter(|s| !s.starts_with("--"))
                    {
                        task.local(source.trim_matches(['[', ']', ',']))?;
                    }
                }
            }
            "EXPOSE" => {
                for port in words {
                    task.port(port)
                }
            }
            "VOLUME" => task.mount("anonymous"),
            "RUN" => {
                for mount in words.filter_map(|w| w.strip_prefix("--mount=")) {
                    task.mount_options(mount, "bind")?;
                }
            }
            _ => (),
        }
    }
    if stage == 0 {
        task.blockers.insert("unknown_target");
    }
    Ok(task)
}

pub(super) fn compose(path: &str, text: &str, tasks: &mut Vec<Task>) -> R<()> {
    let start = tasks.len();
    let mut services = false;
    let mut service_indent = None;
    let mut field = "";
    let mut field_indent = 0;
    for line in text.lines() {
        let value = line.trim();
        if value.is_empty() || value.starts_with('#') {
            continue;
        }
        let indent = line.len() - line.trim_start().len();
        let (key, raw) = value
            .split_once(':')
            .map_or((value, ""), |(k, v)| (scalar(k), v.trim()));
        if indent == 0 {
            services = key == "services";
            service_indent = None;
            continue;
        }
        if !services {
            continue;
        }
        let level = *service_indent.get_or_insert(indent);
        if indent == level {
            if tasks.len() >= 4096 {
                return Err("Too many inventory tasks".into());
            }
            let mut task = Task::new("compose", path, key, Route::Container);
            task.blockers.insert("unreviewed_compose");
            task.observe(raw);
            tasks.push(task);
            field = "";
            field_indent = usize::MAX;
        } else if indent > level {
            let task = tasks.last_mut().unwrap();
            task.observe(value);
            if let Some(item) = value.strip_prefix("- ") {
                if let ("volumes", Some(kind)) = (field, item.strip_prefix("type:")) {
                    task.mount_type(kind);
                } else if let ("ports", Some((_, port))) = (field, item.split_once(": ")) {
                    task.port(port);
                } else {
                    task.compose_value(field, item.trim())?;
                }
            } else if indent <= field_indent {
                field = key;
                field_indent = indent;
                task.compose_value(field, raw)?;
            } else if field == "build" {
                task.compose_value(key, raw)?;
            } else if field == "ports" && matches!(key, "target" | "published") {
                task.port(raw);
            } else if field == "volumes" && key == "source" {
                task.mount_source(raw)?;
            }
        }
    }
    // Preserve Docker dependencies even in unsupported flow syntax, extension fields or includes.
    let mut file = Task::new("compose", path, "stack", Route::Container);
    file.observe(text);
    if tasks.len() == start || !file.blockers.is_empty() {
        file.blockers.insert("unreviewed_compose");
        tasks.push(file);
    }
    Ok(())
}

pub(super) fn ci(path: &str, text: &str, tasks: &mut Vec<Task>) -> R<()> {
    let mut pipeline = Task::new("ci", path, "pipeline", Route::Unknown);
    pipeline.blockers.insert("unreviewed_ci");
    pipeline.command(text)?;
    for (number, line) in text.lines().enumerate() {
        let Some((key, value)) = line.trim().trim_start_matches("- ").split_once(':') else {
            continue;
        };
        match key {
            "uses" | "run" | "script" | "before_script" | "after_script" => {
                let mut step =
                    Task::new("ci", path, &format!("step-{}", number + 1), Route::Unknown);
                step.blockers.insert("unreviewed_ci");
                step.command(value)?;
                if tasks.len() >= 4096 {
                    return Err("Too many inventory tasks".into());
                }
                tasks.push(step);
            }
            "image" => pipeline.image(value),
            "platform" | "platforms" => pipeline.platform(value),
            _ => (),
        }
    }
    tasks.push(pipeline);
    Ok(())
}
