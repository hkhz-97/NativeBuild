use crate::R;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::os::unix::fs::PermissionsExt;
use std::{
    fs,
    path::{Path, PathBuf},
};
const OCI: &str = "application/vnd.oci.image";
fn blob(out: &Path, kind: &str, data: &[u8]) -> R<Value> {
    let hex = format!("{:x}", Sha256::digest(data));
    fs::write(out.join("blobs/sha256").join(&hex), data)?;
    Ok(
        json!({"mediaType":format!("{OCI}.{kind}"),"digest":format!("sha256:{hex}"),"size":data.len()}),
    )
}
fn valid(s: &str) -> bool {
    !s.is_empty()
        && s.split('/').all(|c| {
            !matches!(c, "" | "." | "..")
                && !c.starts_with(".wh.")
                && c.bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
        })
}
pub(super) struct Recipe {
    cfg: Value,
    copies: Vec<(PathBuf, String, u32)>,
}

pub(super) fn architecture(platform: &str) -> R<&str> {
    match platform {
        "linux/arm64" => Ok("arm64"),
        "linux/amd64" => Ok("amd64"),
        _ => Err("Expected linux/arm64 or linux/amd64".into()),
    }
}

pub(super) fn parse(ctx: &Path, files: &[String]) -> R<Recipe> {
    let mut remaining = 512_u64 * 1024 * 1024;
    let mut cfg = json!({"WorkingDir":"/"});
    let mut vars = vec![(
        "PATH",
        "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    )];
    let mut copies = vec![];
    let mut started = false;
    let mut seen = std::collections::BTreeSet::new();
    let dockerfile = ctx.join("Dockerfile");
    if !dockerfile.symlink_metadata()?.is_file() {
        return Err("Expected regular Dockerfile".into());
    }
    let input = fs::read_to_string(dockerfile)?;
    for (i, line) in input.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        if line.starts_with('#') && !line.contains('=') {
            continue;
        }
        let (op, arg) = line.split_once(char::is_whitespace).unwrap_or((line, ""));
        let arg = arg.trim();
        let err = format!("Line {}: unsupported {} or invalid arguments", i + 1, op);
        if !started {
            if !op.eq_ignore_ascii_case("FROM") || arg != "scratch" {
                return Err(err.into());
            }
            started = true;
            continue;
        }
        match op.to_ascii_uppercase().as_str() {
            "COPY" => {
                let p: Vec<_> = arg.split_whitespace().collect();
                if p.len() != 2 || !valid(p[0]) || p[0].starts_with('-') || p[0] == "Dockerfile" {
                    return Err(err.into());
                }
                let dst = p[1]
                    .strip_prefix('/')
                    .filter(|s| valid(s))
                    .ok_or(err.as_str())?;
                if seen.iter().any(|d: &&str| {
                    dst == *d
                        || dst.starts_with(&format!("{d}/"))
                        || d.starts_with(&format!("{dst}/"))
                }) {
                    return Err(err.into());
                }
                seen.insert(dst);
                if files
                    .binary_search_by(|name| name.as_str().cmp(p[0]))
                    .is_err()
                {
                    return Err(format!("Line {}: source missing, excluded by .dockerignore or Dockerfile.dockerignore, or filtered by context policy",i+1).into());
                }
                let mut path = ctx.to_owned();
                for part in p[0].split('/') {
                    path.push(part);
                    if path
                        .symlink_metadata()
                        .map_err(|_| err.as_str())?
                        .is_symlink()
                    {
                        return Err(err.into());
                    }
                }
                let m = path.metadata()?;
                remaining = remaining
                    .checked_sub(m.len())
                    .ok_or_else(|| format!("Line {}: COPY payload exceeds 512 MiB", i + 1))?;
                if !m.is_file() {
                    return Err(err.into());
                }
                copies.push((path, dst.to_owned(), m.permissions().mode() & 0o777));
            }
            "CMD" | "ENTRYPOINT" => {
                let cmd: Vec<String> = serde_json::from_str(arg).map_err(|_| err.as_str())?;
                if cmd.is_empty() || cmd.iter().any(|s| s.contains('\0')) {
                    return Err(err.into());
                }
                cfg[if op.eq_ignore_ascii_case("CMD") {
                    "Cmd"
                } else {
                    "Entrypoint"
                }] = json!(cmd);
            }
            "ENV" => {
                let (k, v) = arg.split_once('=').ok_or(err.as_str())?;
                if k.is_empty()
                    || !k.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
                    || !valid(v)
                {
                    return Err(err.into());
                }
                if let Some(pair) = vars.iter_mut().find(|pair| pair.0 == k) {
                    pair.1 = v;
                } else {
                    vars.push((k, v));
                }
            }
            "USER" if arg.parse::<u32>().is_ok() => cfg["User"] = json!(arg),
            "LABEL" => {
                let (k, v) = arg.split_once('=').ok_or(err.as_str())?;
                if !valid(k) || !valid(v) {
                    return Err(err.into());
                }
                cfg["Labels"][k] = json!(v);
            }
            _ => return Err(err.into()),
        }
    }
    if !started || copies.is_empty() {
        return Err("Expected FROM scratch and at least one COPY".into());
    }
    for f in ["Dockerfile.dockerignore", ".dockerignore"] {
        if ctx.join(f).try_exists()? {
            return Err(format!("Local packaging does not support {f}").into());
        }
    }
    cfg["Env"] = json!(vars
        .iter()
        .map(|(k, v)| format!("{k}={v}"))
        .collect::<Vec<_>>());
    Ok(Recipe { cfg, copies })
}

pub(super) fn build(recipe: Recipe, platform: &str, out: &Path) -> R<()> {
    let arch = architecture(platform)?;
    let Recipe { cfg, copies } = recipe;
    fs::create_dir(out)?;
    fs::create_dir_all(out.join("blobs/sha256"))?;
    let temp = out.join("layer.tar");
    let file = fs::File::create_new(&temp)?;
    let mut tar = tar::Builder::new(std::io::BufWriter::new(file));
    for (src, dst, mode) in copies {
        let data = fs::File::open(src)?;
        let mut h = tar::Header::new_ustar();
        h.set_size(data.metadata()?.len());
        h.set_mode(mode);
        h.set_uid(0);
        h.set_gid(0);
        h.set_mtime(0);
        h.set_cksum();
        tar.append_data(&mut h, dst, data)?;
    }
    tar.into_inner()?.into_inner()?;
    let mut hash = Sha256::new();
    let size = std::io::copy(&mut fs::File::open(&temp)?, &mut hash)?;
    let hex = format!("{:x}", hash.finalize());
    fs::rename(&temp, out.join("blobs/sha256").join(&hex))?;
    let layer = json!({"mediaType":format!("{OCI}.layer.v1.tar"),"digest":format!("sha256:{hex}"),"size":size});
    let config = blob(
        out,
        "config.v1+json",
        &serde_json::to_vec(
            &json!({"architecture":arch,"os":"linux","config":cfg,"rootfs":{"type":"layers","diff_ids":[layer["digest"]]}}),
        )?,
    )?;
    let mut manifest = blob(
        out,
        "manifest.v1+json",
        &serde_json::to_vec(
            &json!({"schemaVersion":2,"mediaType":format!("{OCI}.manifest.v1+json"),"config":config,"layers":[layer]}),
        )?,
    )?;
    manifest["platform"] = json!({"os":"linux","architecture":arch});
    manifest["annotations"] = json!({"org.opencontainers.image.ref.name":"latest"});
    fs::write(out.join("oci-layout"), r#"{"imageLayoutVersion":"1.0.0"}"#)?;
    fs::write(
        out.join("index.json"),
        serde_json::to_vec(
            &json!({"schemaVersion":2,"mediaType":format!("{OCI}.index.v1+json"),"manifests":[manifest]}),
        )?,
    )?;
    Ok(())
}
