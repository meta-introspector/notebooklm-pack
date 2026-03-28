/// notebooklm-pack — SOP-NBLM-PACK-001 rewrite in Rust
/// Parallel repo text collection + n-gram clustering into ≤50 NotebookLM sources.
/// Uses crossbeam channels + rayon for 24-CPU parallelism.
/// Memory-safe: streams text to disk per repo, only holds n-grams in memory.
use clap::Parser;
use crossbeam::channel;
use rayon::prelude::*;
use serde::Serialize;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use walkdir::WalkDir;

const MAX_WORDS: usize = 450_000;
const MAX_BYTES: usize = 190 * 1024 * 1024;
const NGRAM_SIZE: usize = 3;
const NGRAM_SAMPLE: usize = 50_000; // words sampled for clustering

static EXTS: &[&str] = &[
    "md", "rs", "toml", "txt", "json", "nix", "py", "sh", "lean", "v",
];
static SKIP: &[&str] = &[
    ".git", "target", "node_modules", ".cargo", "result", "vendor",
];

#[derive(Parser)]
#[command(name = "notebooklm-pack", about = "Pack repos into NotebookLM sources")]
struct Args {
    /// File with one repo path per line, or directory to scan
    repo_list: PathBuf,
    /// Output directory for source files
    output_dir: PathBuf,
    /// Max sources (default 50)
    #[arg(long, default_value = "50")]
    max_sources: usize,
}

#[derive(Serialize)]
struct ManifestEntry {
    file: String,
    repos: Vec<String>,
    words: usize,
    bytes: usize,
}

struct RepoInfo {
    name: String,
    path: PathBuf,
    temp_file: PathBuf,
    words: usize,
    bytes: usize,
    ngrams: HashSet<[u32; NGRAM_SIZE]>,
}

fn should_skip(path: &Path) -> bool {
    path.components().any(|c| {
        let s = c.as_os_str().to_str().unwrap_or("");
        SKIP.iter().any(|sk| s == *sk)
    })
}

fn has_ext(path: &Path) -> bool {
    path.extension()
        .and_then(|e| e.to_str())
        .map(|e| EXTS.contains(&e))
        .unwrap_or(false)
}

fn hash_word(w: &str) -> u32 {
    let mut h: u32 = 0;
    for b in w.bytes() {
        h = h.wrapping_mul(31).wrapping_add(b as u32);
    }
    h
}

fn collect_repo(repo_path: &Path, temp_dir: &Path) -> Option<RepoInfo> {
    let name = repo_path.file_name()?.to_str()?.to_string();
    let temp_file = temp_dir.join(format!("{}.txt", &name));
    let mut out = fs::File::create(&temp_file).ok()?;
    let mut total_words: usize = 0;
    let mut total_bytes: usize = 0;
    let mut sample_words: Vec<u32> = Vec::new();

    for entry in WalkDir::new(repo_path)
        .into_iter()
        .filter_entry(|e| !should_skip(e.path()))
        .flatten()
    {
        let p = entry.path();
        if !p.is_file() || !has_ext(p) {
            continue;
        }
        let content = match fs::read_to_string(p) {
            Ok(c) if c.len() > 50 => c,
            _ => continue,
        };
        let rel = p.strip_prefix(repo_path).unwrap_or(p);
        let header = format!("=== {} ===\n", rel.display());
        let _ = out.write_all(header.as_bytes());
        let _ = out.write_all(content.as_bytes());
        let _ = out.write_all(b"\n");

        let wc = content.split_whitespace().count();
        total_words += wc;
        total_bytes += header.len() + content.len() + 1;

        if sample_words.len() < NGRAM_SAMPLE {
            for w in content.split_whitespace().take(NGRAM_SAMPLE - sample_words.len()) {
                sample_words.push(hash_word(&w.to_lowercase()));
            }
        }
    }

    if total_words < 10 {
        let _ = fs::remove_file(&temp_file);
        return None;
    }

    let mut ngrams = HashSet::new();
    if sample_words.len() >= NGRAM_SIZE {
        for win in sample_words.windows(NGRAM_SIZE) {
            ngrams.insert([win[0], win[1], win[2]]);
        }
    }

    Some(RepoInfo {
        name,
        path: repo_path.to_path_buf(),
        temp_file,
        words: total_words,
        bytes: total_bytes,
        ngrams,
    })
}

fn jaccard(a: &HashSet<[u32; NGRAM_SIZE]>, b: &HashSet<[u32; NGRAM_SIZE]>) -> f64 {
    let inter = a.intersection(b).count();
    let union = a.union(b).count();
    if union == 0 { 0.0 } else { inter as f64 / union as f64 }
}

fn main() {
    let args = Args::parse();
    fs::create_dir_all(&args.output_dir).unwrap();
    let temp_dir = args.output_dir.join("_tmp");
    fs::create_dir_all(&temp_dir).unwrap();

    // Read repo list
    let repos: Vec<PathBuf> = if args.repo_list.is_file() {
        fs::read_to_string(&args.repo_list)
            .unwrap()
            .lines()
            .filter(|l| !l.is_empty())
            .map(PathBuf::from)
            .filter(|p| p.is_dir())
            .collect()
    } else {
        fs::read_dir(&args.repo_list)
            .unwrap()
            .flatten()
            .map(|e| e.path())
            .filter(|p| p.is_dir() && p.join(".git").exists())
            .collect()
    };
    eprintln!("STEP 1: {} repos", repos.len());

    // Parallel collection via rayon (uses all 24 CPUs)
    eprintln!("STEP 2: Collecting text (parallel)...");
    let (tx, rx) = channel::unbounded::<String>();

    let temp_dir_clone = temp_dir.clone();
    let repo_infos: Vec<RepoInfo> = repos
        .par_iter()
        .filter_map(|repo_path| {
            let info = collect_repo(repo_path, &temp_dir_clone);
            if let Some(ref i) = info {
                let _ = tx.send(format!("  {}: {} words, {}KB", i.name, i.words, i.bytes / 1024));
            }
            info
        })
        .collect();

    drop(tx);
    for msg in rx {
        eprintln!("{}", msg);
    }
    eprintln!("  {} repos with content", repo_infos.len());

    // Cluster by n-gram similarity
    eprintln!("STEP 3: Clustering into ≤{} sources", args.max_sources);
    let mut sorted: Vec<usize> = (0..repo_infos.len()).collect();
    sorted.sort_by(|a, b| repo_infos[*b].words.cmp(&repo_infos[*a].words));

    let mut clusters: Vec<Vec<usize>> = Vec::new();
    let mut assigned: HashSet<usize> = HashSet::new();

    for &i in &sorted {
        if assigned.contains(&i) {
            continue;
        }
        let mut cluster = vec![i];
        assigned.insert(i);
        let mut cw = repo_infos[i].words;
        let mut cb = repo_infos[i].bytes;

        for &j in &sorted {
            if assigned.contains(&j) {
                continue;
            }
            if cw + repo_infos[j].words > MAX_WORDS || cb + repo_infos[j].bytes > MAX_BYTES {
                continue;
            }
            let remaining = repo_infos.len() - assigned.len();
            let slots_left = args.max_sources.saturating_sub(clusters.len() + 1);
            let sim = jaccard(&repo_infos[i].ngrams, &repo_infos[j].ngrams);
            if sim > 0.05 || remaining > slots_left {
                cluster.push(j);
                assigned.insert(j);
                cw += repo_infos[j].words;
                cb += repo_infos[j].bytes;
            }
        }
        clusters.push(cluster);
        if clusters.len() >= args.max_sources {
            let remaining: Vec<usize> = (0..repo_infos.len())
                .filter(|x| !assigned.contains(x))
                .collect();
            if !remaining.is_empty() {
                clusters.last_mut().unwrap().extend(remaining.iter());
                assigned.extend(remaining);
            }
            break;
        }
    }
    eprintln!("  {} clusters", clusters.len());

    // Write source files
    eprintln!("STEP 4: Writing sources");
    let mut manifest: Vec<ManifestEntry> = Vec::new();

    for (ci, cluster) in clusters.iter().enumerate() {
        let names: Vec<&str> = cluster.iter().map(|&i| repo_infos[i].name.as_str()).collect();
        let total_words: usize = cluster.iter().map(|&i| repo_infos[i].words).sum();

        let fname = format!("source_{:02}.txt", ci + 1);
        let out_path = args.output_dir.join(&fname);
        let mut out = fs::File::create(&out_path).unwrap();

        writeln!(out, "# NotebookLM Source {}/{}", ci + 1, clusters.len()).unwrap();
        writeln!(out, "# Repos: {}", names.join(", ")).unwrap();
        writeln!(out, "# Words: {}", total_words).unwrap();
        writeln!(out).unwrap();

        for &i in cluster {
            let ri = &repo_infos[i];
            writeln!(out, "\n{}", "=".repeat(60)).unwrap();
            writeln!(out, "REPO: {} ({} words)", ri.name, ri.words).unwrap();
            writeln!(out, "{}\n", "=".repeat(60)).unwrap();

            if let Ok(text) = fs::read_to_string(&ri.temp_file) {
                out.write_all(text.as_bytes()).unwrap();
            }
        }

        let actual_bytes = out_path.metadata().map(|m| m.len() as usize).unwrap_or(0);
        eprintln!("  {}: {} ({} words, {}KB)", fname, names.join(", "), total_words, actual_bytes / 1024);

        manifest.push(ManifestEntry {
            file: fname,
            repos: names.iter().map(|s| s.to_string()).collect(),
            words: total_words,
            bytes: actual_bytes,
        });
    }

    // Write manifest
    let manifest_json = serde_json::json!({
        "sources": manifest.len(),
        "manifest": manifest,
    });
    fs::write(
        args.output_dir.join("manifest.json"),
        serde_json::to_string_pretty(&manifest_json).unwrap(),
    ).unwrap();

    // Cleanup temp
    let _ = fs::remove_dir_all(&temp_dir);

    eprintln!("\n=== DONE: {} sources in {} ===", manifest.len(), args.output_dir.display());
}
