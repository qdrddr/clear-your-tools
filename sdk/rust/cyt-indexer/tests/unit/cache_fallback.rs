#![allow(clippy::unwrap_used)]

use std::path::PathBuf;

use cyt_indexer::cache::test_guard::CacheConfigTestGuard;
use cyt_indexer::cache::{
    CachePolicy, CacheStatus, build_or_open_bm25_index, disk_available,
    ensure_tool_catalog_from_entries, tool_definition_content_hash,
};
use serde_json::json;

fn disk_cache_test_guard() -> CacheConfigTestGuard {
    CacheConfigTestGuard::with_patch(&json!({ "async_disk_writes": false }))
}

fn sample_tool_entry(name: &str) -> serde_json::Value {
    json!({
        "id": name,
        "server": "",
        "tool": name,
        "summary": "Read a file",
        "full_schema": {
            "id": name,
            "name": name,
            "description": "Read a file",
            "inputSchema": {"type": "object", "properties": {}}
        }
    })
}

fn unavailable_disk_cache_path() -> PathBuf {
    if cfg!(windows) {
        PathBuf::from(r"Z:\__cyt_nonexistent_drive\cyt-cache-test")
    } else {
        PathBuf::from("/nonexistent-root/cyt-cache-test")
    }
}

#[test]
fn disk_available_false_for_missing_home_subpath() {
    assert!(!disk_available(&unavailable_disk_cache_path()));
}

#[test]
fn bm25_index_memory_fallback_when_force_memory() {
    let corpus = ["alpha beta", "gamma delta"];
    let result =
        build_or_open_bm25_index(&corpus, "test-fingerprint", CachePolicy::ForceMemory).unwrap();
    assert!(!result.disk_backed);
    assert_eq!(result.cache_status, CacheStatus::MemoryFallback);
}

#[test]
fn bm25_index_builds_in_memory_for_empty_corpus() {
    let result = build_or_open_bm25_index(&[], "empty", CachePolicy::Auto).unwrap();
    assert!(!result.disk_backed);
    assert_eq!(result.cache_status, CacheStatus::MemoryFallback);
}

#[test]
fn force_memory_env_disables_disk() {
    let _guard = disk_cache_test_guard();
    unsafe {
        std::env::set_var("CYT_CACHE_FORCE_MEMORY", "1");
    }
    let tmp = std::env::temp_dir().join(format!("cyt-cache-{}", std::process::id()));
    let _ = std::fs::create_dir_all(&tmp);
    assert!(!disk_available(&tmp));
    let _ = std::fs::remove_dir_all(&tmp);
    unsafe {
        std::env::remove_var("CYT_CACHE_FORCE_MEMORY");
    }
}

#[test]
fn tool_catalog_disk_hit_skips_rebuild() {
    let _guard = disk_cache_test_guard();
    let tmp = std::env::temp_dir().join(format!("cyt-tools-cache-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    let entry = sample_tool_entry("read_file");
    let content_hash = tool_definition_content_hash(&entry["full_schema"]);
    let per_tool_dir = tmp.join(&content_hash);
    let enums: Vec<serde_json::Value> = vec![];

    let first = ensure_tool_catalog_from_entries(
        std::slice::from_ref(&entry),
        &enums,
        "",
        &tmp,
        CachePolicy::Auto,
    )
    .unwrap();
    assert!(first.disk_backed);
    assert_eq!(first.cache_status, CacheStatus::Miss);
    assert!(per_tool_dir.join("schemas").is_dir());
    assert!(!per_tool_dir.join("manifest.json").exists());

    let second = ensure_tool_catalog_from_entries(
        std::slice::from_ref(&entry),
        &enums,
        "",
        &tmp,
        CachePolicy::Auto,
    )
    .unwrap();
    assert!(second.disk_backed);
    assert_eq!(second.cache_status, CacheStatus::Hit);
    assert!(second.data.catalog.get("json").is_some());

    let _ = std::fs::remove_dir_all(&tmp);
}

#[test]
fn shared_tool_reuses_per_tool_cache_dir() {
    let _guard = disk_cache_test_guard();
    let tmp = std::env::temp_dir().join(format!("cyt-tools-cache-shared-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    let entry = sample_tool_entry("shared_tool");
    let content_hash = tool_definition_content_hash(&entry["full_schema"]);
    let per_tool_dir = tmp.join(&content_hash);
    let enums: Vec<serde_json::Value> = vec![];

    ensure_tool_catalog_from_entries(
        std::slice::from_ref(&entry),
        &enums,
        "",
        &tmp,
        CachePolicy::Auto,
    )
    .unwrap();

    let other_catalog = vec![entry, sample_tool_entry("other_tool")];
    let result =
        ensure_tool_catalog_from_entries(&other_catalog, &enums, "", &tmp, CachePolicy::Auto)
            .unwrap();
    assert_eq!(result.cache_status, CacheStatus::Miss);
    assert!(per_tool_dir.join("schemas").is_dir());
    assert_eq!(result.data.index.tools.len(), 2);

    let _ = std::fs::remove_dir_all(&tmp);
}

#[test]
fn disk_available_ignores_leftover_write_probe() {
    let _guard = disk_cache_test_guard();
    let tmp = std::env::temp_dir().join(format!("cyt-cache-probe-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    std::fs::create_dir_all(&tmp).unwrap();
    // Orphan from a process killed between probe create and remove.
    std::fs::write(tmp.join(".cyt_write_probe"), b"").unwrap();

    assert!(disk_available(&tmp));
    assert!(disk_available(&tmp.join("not-created-yet")));

    let leftovers: Vec<_> = std::fs::read_dir(&tmp)
        .unwrap()
        .filter_map(Result::ok)
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .filter(|name| name != ".cyt_write_probe")
        .collect();
    assert!(
        leftovers.is_empty(),
        "probe files left behind: {leftovers:?}"
    );
    let _ = std::fs::remove_dir_all(&tmp);
}

#[test]
fn disk_available_survives_parallel_probes() {
    let _guard = disk_cache_test_guard();
    let tmp = std::env::temp_dir().join(format!("cyt-cache-probe-par-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    std::fs::create_dir_all(&tmp).unwrap();

    let threads: Vec<_> = (0..8)
        .map(|_| {
            let dir = tmp.clone();
            std::thread::spawn(move || (0..50).all(|_| disk_available(&dir)))
        })
        .collect();
    for thread in threads {
        assert!(thread.join().unwrap());
    }
    let _ = std::fs::remove_dir_all(&tmp);
}

#[test]
fn bm25_index_falls_back_to_memory_when_disk_build_fails() {
    use cyt_indexer::bm25::{configure_search, search_snapshot};

    let _guard = disk_cache_test_guard();
    let tmp = std::env::temp_dir().join(format!("cyt-bm25-fallback-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&tmp);
    let fingerprint = format!("disk-build-fails-{}", std::process::id());
    let root = tmp.join(&fingerprint);
    std::fs::create_dir_all(&root).unwrap();
    // A regular file where the tantivy directory belongs: it cannot be opened as an
    // index and `build_disk_index` cannot replace it with a directory.
    std::fs::write(root.join("tantivy"), b"not an index").unwrap();

    let prev = search_snapshot();
    let mut cfg = prev.clone();
    cfg.index_dir.clone_from(&tmp);
    configure_search(&cfg);
    let result =
        build_or_open_bm25_index(&["alpha beta", "gamma"], &fingerprint, CachePolicy::Auto);
    configure_search(&prev);

    let result = result.unwrap();
    assert!(!result.disk_backed);
    assert_eq!(result.cache_status, CacheStatus::MemoryFallback);
    assert!(!root.join(".build.lock").exists());
    let _ = std::fs::remove_dir_all(&tmp);
}
