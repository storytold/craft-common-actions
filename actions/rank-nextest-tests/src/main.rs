use rank_nextest_tests::{Affected, Inventory, Source, build_plan, render_tool_config};
use std::{env, error::Error, fs, path::PathBuf};

fn run() -> Result<(), Box<dyn Error>> {
    let mut args = env::args_os().skip(1);
    let mut next = || {
        args.next()
            .ok_or("expected plan, inventory, merge, base, tree, cap and output directory")
    };
    let plan_path = PathBuf::from(next()?);
    let inventory_path = PathBuf::from(next()?);
    let source = Source {
        merge: next()?
            .into_string()
            .map_err(|_| "invalid merge identity")?,
        base: next()?.into_string().map_err(|_| "invalid base identity")?,
        tree: next()?.into_string().map_err(|_| "invalid tree identity")?,
    };
    let cap = next()?
        .into_string()
        .map_err(|_| "invalid priority cap")?
        .parse()?;
    let output_dir = PathBuf::from(next()?);
    if args.next().is_some() {
        return Err("unexpected ranking arguments".into());
    }

    let affected: Affected = serde_json::from_slice(&fs::read(plan_path)?)?;
    if source != affected.source || !source.is_complete() {
        return Err("affected-check plan belongs to a different tested merge, base or tree".into());
    }
    let inventory: Inventory = serde_json::from_slice(&fs::read(inventory_path)?)?;
    let rows = build_plan(&affected, &inventory, cap)?;
    fs::create_dir(&output_dir)?;
    fs::write(
        output_dir.join("plan.json"),
        serde_json::to_vec_pretty(&rows)?,
    )?;
    let config = render_tool_config(&rows);
    if !config.is_empty() {
        fs::write(output_dir.join("priority.toml"), config)?;
    }
    Ok(())
}

fn main() {
    if let Err(error) = run() {
        eprintln!("rank-nextest-tests: {error}");
        std::process::exit(1);
    }
}
