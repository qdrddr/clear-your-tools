use std::path::{Path, PathBuf};

const HEADER_NAME: &str = "cyt_indexer.h";
/// `0` never touches the source tree; `1` makes a failed source-tree update a build error.
const WRITE_HEADER_ENV: &str = "CYT_WRITE_HEADER";

fn main() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=Cargo.toml");
    if std::env::var("CARGO_FEATURE_NODE").is_ok() {
        napi_build::setup();
    }
    if std::env::var("CARGO_FEATURE_FFI").is_ok() {
        let crate_dir = std::env::var("CARGO_MANIFEST_DIR")?;
        // Generate into OUT_DIR: the source tree may be read-only (registry, vendored).
        let generated = PathBuf::from(std::env::var("OUT_DIR")?).join(HEADER_NAME);
        let config = cbindgen::Config::from_file("cbindgen.toml")?;
        cbindgen::Builder::new()
            .with_crate(&crate_dir)
            .with_src("src/bindings/cbindgen_stubs.rs")
            .with_config(config)
            .generate()?
            .write_to_file(&generated);
        sync_tracked_header(&generated, &PathBuf::from(&crate_dir).join(HEADER_NAME))?;
        println!("cargo:rerun-if-changed=src/ffi/");
        println!("cargo:rerun-if-changed=src/bindings/");
        println!("cargo:rerun-if-changed=cbindgen.toml");
        println!("cargo:rerun-if-changed={HEADER_NAME}");
        println!("cargo:rerun-if-env-changed={WRITE_HEADER_ENV}");
    }
    Ok(())
}

/// Refresh the checked-in header from the generated one, only when it is out of date.
///
/// An up-to-date header (every published or vendored copy, and concurrent builds for
/// several targets) is never rewritten, so the build leaves the source tree alone.
fn sync_tracked_header(generated: &Path, tracked: &Path) -> Result<(), Box<dyn std::error::Error>> {
    let mode = std::env::var(WRITE_HEADER_ENV).unwrap_or_default();
    if mode == "0" {
        return Ok(());
    }
    // Compare and store with LF endings: a CRLF checkout of cbindgen.toml leaks CRLF
    // into the generated header, which is not a real change.
    let fresh = normalize_newlines(&std::fs::read(generated)?);
    if std::fs::read(tracked).is_ok_and(|current| normalize_newlines(&current) == fresh) {
        return Ok(());
    }
    let staged = tracked.with_extension(format!("h.{}.tmp", std::process::id()));
    let written = std::fs::write(&staged, &fresh).and_then(|()| std::fs::rename(&staged, tracked));
    if let Err(err) = written {
        let _ = std::fs::remove_file(&staged);
        if mode == "1" {
            return Err(format!("cannot update {}: {err}", tracked.display()).into());
        }
        println!(
            "cargo:warning={HEADER_NAME} is out of date and {} is not writable ({err}); \
             using {}",
            tracked.display(),
            generated.display()
        );
    }
    Ok(())
}

fn normalize_newlines(bytes: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(bytes.len());
    for (i, &byte) in bytes.iter().enumerate() {
        if byte == b'\r' && bytes.get(i + 1) == Some(&b'\n') {
            continue;
        }
        out.push(byte);
    }
    out
}
