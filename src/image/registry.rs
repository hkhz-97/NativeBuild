//! A small OCI Distribution client over the system curl. Credentials reach curl
//! through an unlinked file on stdin, never through arguments or output.
use crate::{
    task::{self, Interrupts},
    R,
};
use serde_json::Value;
use std::cell::RefCell;
use std::fs::{self, File};
use std::io::{Seek, Write};
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};

#[derive(Clone, Copy, Default, PartialEq, clap::ValueEnum)]
pub enum Credentials {
    /// Send no credentials
    #[default]
    None,
    /// Read one internet password for this registry from the macOS keychain
    Keychain,
    /// Read NATIVEBUILD_REGISTRY_HOST, _USERNAME and _PASSWORD
    Env,
}

/// HOST[:PORT]/REPOSITORY with a tag, a digest or both.
pub(super) struct Reference {
    pub host: String,
    pub repository: String,
    pub tag: Option<String>,
    pub digest: Option<String>,
}

fn matches(pattern: &str, text: &str) -> R<bool> {
    Ok(regex::Regex::new(pattern)?.is_match(text))
}

impl Reference {
    pub fn parse(text: &str) -> R<Self> {
        const USE: &str = "Use HOST/REPOSITORY:TAG or HOST/REPOSITORY@sha256:DIGEST";
        let (rest, digest) = match text.split_once('@') {
            Some((rest, digest)) => (rest, Some(digest.to_owned())),
            None => (text, None),
        };
        let (host, path) = rest.split_once('/').ok_or(USE)?;
        let (repository, tag) = match path.rsplit_once(':') {
            Some((path, tag)) => (path, Some(tag.to_owned())),
            None => (path, None),
        };
        let valid = matches(
            r"^(localhost|127\.0\.0\.1|[a-z0-9-]+(\.[a-z0-9-]+)+)(:[0-9]{1,5})?$",
            host,
        )? && matches(
            r"^[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*(/[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*)*$",
            repository,
        )? && repository.len() < 200
            && match &tag {
                Some(tag) => matches(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,127}$", tag)?,
                None => digest.is_some(),
            }
            && match &digest {
                Some(digest) => matches(r"^sha256:[0-9a-f]{64}$", digest)?,
                None => true,
            };
        if !valid {
            return Err(USE.into());
        }
        Ok(Self {
            host: host.into(),
            repository: repository.into(),
            tag,
            digest,
        })
    }

    pub fn wanted(&self) -> &str {
        self.digest
            .as_deref()
            .or(self.tag.as_deref())
            .unwrap_or_default()
    }
}

enum Auth {
    None,
    Bearer(String),
    Basic,
}

pub(super) struct Response {
    pub status: u16,
    headers: Vec<(String, String)>,
}

impl Response {
    pub fn header(&self, name: &str) -> Option<&str> {
        self.headers
            .iter()
            .find(|(key, _)| key == name)
            .map(|(_, value)| value.as_str())
    }
}

#[derive(Default)]
pub(super) struct Call<'a> {
    pub method: &'a str,
    pub accept: &'a str,
    pub content: Option<(&'a str, &'a Path)>,
    /// Largest accepted body, written to this path.
    pub output: Option<(&'a Path, u64)>,
    pub redirects: bool,
}

pub(super) struct Session<'a> {
    pub reference: &'a Reference,
    scope: &'static str,
    login: Option<(String, String)>,
    auth: RefCell<Auth>,
    scratch: &'a Path,
    signals: &'a Interrupts,
}

fn origin(host: &str) -> (&'static str, String) {
    let name = host.split(':').next().unwrap_or_default();
    // Plain HTTP can reach only a registry on this machine.
    let scheme = if matches!(name, "localhost" | "127.0.0.1") {
        "http"
    } else {
        "https"
    };
    let host = if host == "docker.io" {
        "registry-1.docker.io"
    } else {
        host
    };
    (scheme, format!("{scheme}://{host}"))
}

/// The configuration format allows escapes only inside double quotes.
fn quoted(value: &str) -> R<String> {
    if value.chars().any(char::is_control) {
        return Err("Invalid character in a registry request".into());
    }
    Ok(format!(
        "\"{}\"",
        value.replace('\\', "\\\\").replace('"', "\\\"")
    ))
}

fn encoded(value: &str) -> String {
    value
        .bytes()
        .map(|byte| match byte {
            b'a'..=b'z' | b'A'..=b'Z' | b'0'..=b'9' | b'-' | b'.' | b'_' | b'~' => {
                (byte as char).to_string()
            }
            _ => format!("%{byte:02X}"),
        })
        .collect()
}

fn login(kind: Credentials, host: &str) -> R<Option<(String, String)>> {
    match kind {
        Credentials::None => Ok(None),
        Credentials::Env => {
            let read = |name: &str| {
                std::env::var(format!("NATIVEBUILD_REGISTRY_{name}"))
                    .ok()
                    .filter(|value| !value.is_empty())
                    .ok_or("Set NATIVEBUILD_REGISTRY_HOST, _USERNAME and _PASSWORD")
            };
            // A secret for one registry must never reach another.
            if read("HOST")? != host {
                return Err("NATIVEBUILD_REGISTRY_HOST names another registry".into());
            }
            Ok(Some((read("USERNAME")?, read("PASSWORD")?)))
        }
        Credentials::Keychain => {
            let find = |secret: bool| -> R<String> {
                let mut command = Command::new("/usr/bin/security");
                command.args(["find-internet-password", "-s", host]);
                if secret {
                    command.arg("-w");
                }
                let output = command
                    .stdin(Stdio::null())
                    .stderr(Stdio::null())
                    .output()?;
                if !output.status.success() {
                    return Err("No keychain password for this registry".into());
                }
                Ok(String::from_utf8(output.stdout).map_err(|_| "Unreadable keychain item")?)
            };
            let item = find(false)?;
            let user = item
                .lines()
                .find_map(|line| line.trim().strip_prefix("\"acct\"<blob>=\""))
                .and_then(|line| line.strip_suffix('"'))
                .ok_or("The keychain item has no account name")?;
            Ok(Some((
                user.into(),
                find(true)?.trim_end_matches('\n').into(),
            )))
        }
    }
}

impl<'a> Session<'a> {
    pub fn open(
        reference: &'a Reference,
        credentials: Credentials,
        push: bool,
        scratch: &'a Path,
        signals: &'a Interrupts,
    ) -> R<Self> {
        Ok(Self {
            reference,
            scope: if push { "pull,push" } else { "pull" },
            login: login(credentials, &reference.host)?,
            auth: RefCell::new(Auth::None),
            scratch,
            signals,
        })
    }

    pub fn url(&self, rest: &str) -> String {
        format!(
            "{}/v2/{}/{rest}",
            origin(&self.reference.host).1,
            self.reference.repository
        )
    }

    /// Resolve an upload location. A token must not follow it to another host.
    pub fn location(&self, response: &Response) -> R<String> {
        let (_, base) = origin(&self.reference.host);
        let target = response
            .header("location")
            .ok_or("Missing upload location")?;
        if target.starts_with('/') && !target.starts_with("//") {
            return Ok(format!("{base}{target}"));
        }
        if target
            .strip_prefix(&base)
            .is_some_and(|rest| rest.starts_with('/'))
        {
            return Ok(target.into());
        }
        Err("The registry redirected the upload to another host".into())
    }

    pub fn send(&self, url: &str, call: &Call) -> R<Response> {
        let response = self.request(url, call, true)?;
        if response.status != 401 {
            return Ok(response);
        }
        // Also covers a token that expired during a long transfer.
        self.authenticate(response.header("www-authenticate").unwrap_or_default())?;
        let response = self.request(url, call, true)?;
        if response.status == 401 {
            return Err("The registry rejected these credentials".into());
        }
        Ok(response)
    }

    fn authenticate(&self, challenge: &str) -> R<()> {
        let (kind, rest) = challenge.split_once(' ').unwrap_or((challenge, ""));
        if kind.eq_ignore_ascii_case("basic") {
            if self.login.is_none() {
                return Err("This registry needs credentials".into());
            }
            *self.auth.borrow_mut() = Auth::Basic;
            return Ok(());
        }
        let field = |name: &str| -> R<Option<String>> {
            let pattern = regex::Regex::new(&format!(r#"(?:^|[,\s]){name}="([^"]*)""#))?;
            Ok(pattern.captures(rest).map(|found| found[1].to_owned()))
        };
        let realm = field("realm")?.unwrap_or_default();
        let (scheme, base) = origin(&self.reference.host);
        let host = |url: &str| -> Option<String> {
            Some(
                url.strip_prefix(scheme)?
                    .strip_prefix("://")?
                    .split(['/', '?', '#'])
                    .next()?
                    .to_owned(),
            )
        };
        let (issuer, registry) = (host(&realm), host(&base).unwrap_or_default());
        let trusted = issuer.as_deref().is_some_and(|issuer| {
            issuer == registry
                || (registry == "registry-1.docker.io" && issuer == "auth.docker.io")
                || (issuer.contains('.') && registry.ends_with(&format!(".{issuer}")))
        });
        if !kind.eq_ignore_ascii_case("bearer") || !trusted {
            return Err("Unsupported registry login. No credentials were sent".into());
        }
        let scope = format!("repository:{}:{}", self.reference.repository, self.scope);
        let mut url = format!(
            "{realm}{}scope={}",
            if realm.contains('?') { '&' } else { '?' },
            encoded(&scope)
        );
        if let Some(service) = field("service")? {
            url.push_str(&format!("&service={}", encoded(&service)));
        }
        *self.auth.borrow_mut() = if self.login.is_some() {
            Auth::Basic
        } else {
            Auth::None
        };
        let path = tempfile::NamedTempFile::new_in(self.scratch)?;
        let response = self.request(
            &url,
            &Call {
                method: "GET",
                output: Some((path.path(), 1024 * 1024)),
                ..Call::default()
            },
            true,
        )?;
        if response.status != 200 {
            return Err("The registry rejected these credentials".into());
        }
        let reply: Value =
            serde_json::from_slice(&fs::read(path.path())?).map_err(|_| "Invalid token reply")?;
        let token = reply["token"]
            .as_str()
            .or(reply["access_token"].as_str())
            .ok_or("Invalid token reply")?;
        *self.auth.borrow_mut() = Auth::Bearer(token.into());
        Ok(())
    }

    fn request(&self, url: &str, call: &Call, authorize: bool) -> R<Response> {
        let headers = tempfile::NamedTempFile::new_in(self.scratch)?;
        let (scheme, _) = origin(&self.reference.host);
        let path = |path: &Path| quoted(path.to_str().ok_or("Use UTF-8 paths")?);
        let mut lines = vec![
            format!("url = {}", quoted(url)?),
            format!("proto = \"={scheme}\""),
            format!("proto-redir = \"={scheme}\""),
            format!("dump-header = {}", path(headers.path())?),
            "globoff".into(),
            "silent".into(),
            "connect-timeout = 15".into(),
            // Stop a stalled transfer without limiting a slow, large one.
            "speed-limit = 1024".into(),
            "speed-time = 60".into(),
        ];
        if call.method == "HEAD" {
            lines.push("head".into());
        } else {
            lines.push(format!("request = {}", quoted(call.method)?));
        }
        if !call.accept.is_empty() {
            lines.push(format!(
                "header = {}",
                quoted(&format!("Accept: {}", call.accept))?
            ));
        }
        if let Some((kind, file)) = call.content {
            lines.push(format!(
                "header = {}",
                quoted(&format!("Content-Type: {kind}"))?
            ));
            lines.push(format!("upload-file = {}", path(file)?));
        } else if call.method == "POST" {
            lines.push("header = \"Content-Length: 0\"".into());
        }
        match call.output {
            Some((file, limit)) => {
                lines.push(format!("output = {}", path(file)?));
                lines.push(format!("max-filesize = {limit}"));
            }
            None => lines.push("output = \"/dev/null\"".into()),
        }
        if call.redirects {
            // curl drops these credentials when a redirect changes the host.
            lines.extend(["location".into(), "max-redirs = 3".into()]);
        }
        if authorize {
            match &*self.auth.borrow() {
                Auth::None => (),
                Auth::Bearer(token) => {
                    lines.push(format!("oauth2-bearer = {}", quoted(token)?));
                }
                Auth::Basic => {
                    let (user, password) = self.login.as_ref().ok_or("Missing credentials")?;
                    if user.contains(':') {
                        return Err("Invalid registry user name".into());
                    }
                    lines.push(format!("user = {}", quoted(&format!("{user}:{password}"))?));
                }
            }
        }
        let mut config = tempfile::tempfile_in(self.scratch)?;
        config.write_all(lines.join("\n").as_bytes())?;
        config.rewind()?;
        self.run(config)?;
        parse(&fs::read_to_string(headers.path())?)
    }

    fn run(&self, config: File) -> R<()> {
        let mut command = Command::new("/usr/bin/curl");
        command
            .args(["--disable", "--config", "-"])
            .env_clear()
            .stdin(config)
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0);
        let status = task::supervise(&mut command, self.signals, || Ok(self.signals.cancelled()))?
            .ok_or("Transfer cancelled")?;
        match status.code() {
            Some(0) => Ok(()),
            Some(63) => Err("The registry sent more data than expected".into()),
            code => Err(format!(
                "Registry connection failed (curl exit {}). Repeat the command to continue",
                code.unwrap_or(-1)
            )
            .into()),
        }
    }
}

/// Keep the last response. Redirects and interim replies come first.
fn parse(text: &str) -> R<Response> {
    let mut found = None;
    for line in text.lines() {
        if line.starts_with("HTTP/") {
            let status = line.split(' ').nth(1).and_then(|code| code.parse().ok());
            found = Some(Response {
                status: status.ok_or("Invalid registry response")?,
                headers: vec![],
            });
        } else if let (Some(response), Some((key, value))) = (&mut found, line.split_once(':')) {
            response
                .headers
                .push((key.to_ascii_lowercase(), value.trim().to_owned()));
        }
    }
    found.ok_or_else(|| "Invalid registry response".into())
}
