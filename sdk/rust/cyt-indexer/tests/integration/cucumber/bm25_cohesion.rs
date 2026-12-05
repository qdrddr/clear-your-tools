//! Runs the Gherkin scenarios in `tests/integration/features/bm25_cohesion.feature`.
//!
//! The feature file is the specification: this harness parses it with the `gherkin` crate
//! (the parser the `cucumber` runner is built on) and maps every step to the public chunker
//! API. An unknown step, an unparsable feature file or a failed expectation exits non-zero.

use std::path::Path;
use std::process::ExitCode;

use cyt_indexer::{Bm25CohesionChunker, Bm25CohesionConfig, CohesionChunk};
use gherkin::{Feature, GherkinEnv, Scenario, Step, StepType};

const FEATURE_PATH: &str = "tests/integration/features/bm25_cohesion.feature";

#[derive(Debug, Default)]
struct Bm25World {
    config: Bm25CohesionConfig,
    text: String,
    chunks: Vec<CohesionChunk>,
    second_run: Vec<CohesionChunk>,
}

fn chunker_for(config: &Bm25CohesionConfig) -> Result<Bm25CohesionChunker, String> {
    Bm25CohesionChunker::new(config.clone()).map_err(|err| format!("chunker config: {err}"))
}

/// Extract the single double-quoted argument of a step such as `input text is "..."`.
fn quoted_arg<'a>(value: &'a str, prefix: &str) -> Option<&'a str> {
    value
        .strip_prefix(prefix)?
        .strip_prefix('"')?
        .strip_suffix('"')
}

fn int_arg(value: &str, prefix: &str, suffix: &str) -> Option<Result<usize, String>> {
    let raw = value.strip_prefix(prefix)?.strip_suffix(suffix)?;
    Some(
        raw.parse::<usize>()
            .map_err(|err| format!("expected an integer in {value:?}: {err}")),
    )
}

fn expect_eq<T: PartialEq + std::fmt::Debug>(
    what: &str,
    left: &T,
    right: &T,
) -> Result<(), String> {
    if left == right {
        Ok(())
    } else {
        Err(format!("{what}: {left:?} != {right:?}"))
    }
}

fn run_given(world: &mut Bm25World, value: &str) -> Result<(), String> {
    if value == "default cohesion config" {
        world.config = Bm25CohesionConfig::default();
        return Ok(());
    }
    if let Some(size) = int_arg(value, "cohesion chunk_size is ", "") {
        world.config = Bm25CohesionConfig {
            chunk_size: size?,
            ..Default::default()
        };
        return Ok(());
    }
    if let Some(text) = quoted_arg(value, "input text is ") {
        text.clone_into(&mut world.text);
        return Ok(());
    }
    Err(format!("undefined Given step: {value:?}"))
}

fn run_when(world: &mut Bm25World, value: &str) -> Result<(), String> {
    match value {
        "the text is chunked" => {
            world.chunks = chunker_for(&world.config)?.chunk(&world.text);
            Ok(())
        }
        "the text is chunked twice" => {
            let chunker = chunker_for(&world.config)?;
            world.chunks = chunker.chunk(&world.text);
            world.second_run = chunker.chunk(&world.text);
            Ok(())
        }
        _ => Err(format!("undefined When step: {value:?}")),
    }
}

fn run_then(world: &Bm25World, value: &str) -> Result<(), String> {
    if value == "there should be 1 chunk equal to the input text" {
        expect_eq("chunk count", &world.chunks.len(), &1)?;
        let chunk = world.chunks.first().ok_or("no chunks")?;
        expect_eq("chunk text", &chunk.text, &world.text)?;
        expect_eq("chunk start_index", &chunk.start_index, &0)?;
        return expect_eq("chunk end_index", &chunk.end_index, &world.text.len());
    }
    if value == "both chunk runs should match" {
        expect_eq("run lengths", &world.chunks.len(), &world.second_run.len())?;
        for (index, (left, right)) in world.chunks.iter().zip(&world.second_run).enumerate() {
            expect_eq(&format!("chunk {index} text"), &left.text, &right.text)?;
        }
        return Ok(());
    }
    if let Some(expected) = int_arg(value, "there should be ", " chunks") {
        return expect_eq("chunk count", &world.chunks.len(), &expected?);
    }
    Err(format!("undefined Then step: {value:?}"))
}

fn run_step(world: &mut Bm25World, step: &Step) -> Result<(), String> {
    match step.ty {
        StepType::Given => run_given(world, &step.value),
        StepType::When => run_when(world, &step.value),
        StepType::Then => run_then(world, &step.value),
    }
}

fn run_scenario(scenario: &Scenario) -> Result<(), String> {
    if !scenario.examples.is_empty() {
        return Err("Scenario Outline examples are not supported by this harness".to_owned());
    }
    let mut world = Bm25World::default();
    for step in &scenario.steps {
        run_step(&mut world, step).map_err(|err| format!("{step}: {err}"))?;
    }
    Ok(())
}

fn load_feature() -> Result<Feature, String> {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join(FEATURE_PATH);
    let feature = Feature::parse_path(&path, GherkinEnv::default())
        .map_err(|err| format!("cannot parse {}: {err}", path.display()))?;
    if feature.background.is_some() || !feature.rules.is_empty() {
        return Err(format!(
            "{}: Background and Rule blocks are not supported by this harness",
            path.display()
        ));
    }
    if feature.scenarios.is_empty() {
        return Err(format!("{}: no scenarios found", path.display()));
    }
    Ok(feature)
}

fn main() -> ExitCode {
    let feature = match load_feature() {
        Ok(feature) => feature,
        Err(err) => {
            eprintln!("error: {err}");
            return ExitCode::FAILURE;
        }
    };
    println!("Feature: {}", feature.name);
    let mut failed = 0_usize;
    for scenario in &feature.scenarios {
        match run_scenario(scenario) {
            Ok(()) => println!("  ok      Scenario: {}", scenario.name),
            Err(err) => {
                failed += 1;
                println!("  FAILED  Scenario: {}\n          {err}", scenario.name);
            }
        }
    }
    let total = feature.scenarios.len();
    println!(
        "{} scenarios: {} passed, {failed} failed",
        total,
        total - failed
    );
    if failed == 0 {
        ExitCode::SUCCESS
    } else {
        ExitCode::FAILURE
    }
}
