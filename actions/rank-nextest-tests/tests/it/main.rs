use rank_nextest_tests::{Affected, Inventory, PlanRow, build_plan, render_tool_config};
use serde_json::{Value, json};

// The synthetic source graph and Nextest inventories are generated in this test.
fn affected_input(changed_paths: Value, roots: Value, dependents: Value, evidence: Value) -> Value {
    json!({
        "version": 1,
        "source": {
            "merge": "a".repeat(40),
            "base": "b".repeat(40),
            "tree": "c".repeat(40)
        },
        "changed_paths": changed_paths,
        "roots": roots,
        "dependents": dependents,
        "evidence": evidence
    })
}

fn suite(binary: &str, package: &str, testcases: Value) -> Value {
    json!({"binary-id": binary, "package-id": package, "testcases": testcases})
}

fn case(ignored: bool, status: &str) -> Value {
    json!({"ignored": ignored, "filter-match": {"status": status}})
}

fn plan(input: Value, inventory: &Inventory, priority_cap: u8) -> Vec<PlanRow> {
    let affected: Affected = serde_json::from_value(input).unwrap();
    build_plan(&affected, inventory, priority_cap).unwrap()
}

fn row<'a>(rows: &'a [PlanRow], binary: &str, name: &str) -> &'a PlanRow {
    rows.iter()
        .find(|row| row.binary_id == binary && row.test_name == name)
        .unwrap_or_else(|| panic!("missing case {binary}::{name}"))
}

#[test]
fn closest_valid_root_wins_independently_of_input_order() {
    let mut input = affected_input(
        json!(["alpha/src/lib.rs", "fixtures/changed.txt"]),
        json!([
            {"package_id": "alpha", "path": "alpha/src/lib.rs", "relation": "changed-member"},
            {"package_id": "reader", "path": "fixtures/changed.txt", "relation": "declared-input"},
            {"package_id": "target", "path": "docs/unchanged.md", "relation": "declared-input"}
        ]),
        json!({
            "alpha": ["middle"],
            "middle": ["target", "far"],
            "reader": ["target"],
            "target": ["middle"]
        }),
        json!([]),
    );
    let inventory = serde_json::from_value(json!({
        "rust-suites": {
            "alpha": suite("alpha", "alpha", json!({"case": case(false, "matches")})),
            "reader": suite("reader", "reader", json!({"case": case(false, "matches")})),
            "middle": suite("middle", "middle", json!({"case": case(false, "matches")})),
            "target": suite("target", "target", json!({"case": case(false, "matches")})),
            "far": suite("far", "far", json!({"case": case(false, "matches")}))
        }
    }))
    .unwrap();

    let rows = plan(input.clone(), &inventory, 30);
    let target = row(&rows, "target", "case").priority.unwrap();
    let middle = row(&rows, "middle", "case").priority.unwrap();
    let far = row(&rows, "far", "case").priority.unwrap();
    assert_eq!(target, middle);
    assert!(target > far);
    let owner = row(&rows, "alpha", "case").priority.unwrap();
    let reader = row(&rows, "reader", "case").priority.unwrap();
    assert!(reader > owner && owner > target);

    input["roots"].as_array_mut().unwrap().reverse();
    input["dependents"]["middle"]
        .as_array_mut()
        .unwrap()
        .reverse();
    let reordered = plan(input, &inventory, 30);
    assert_eq!(
        serde_json::to_value(&rows).unwrap(),
        serde_json::to_value(&reordered).unwrap()
    );
}

#[test]
fn overlay_ranks_only_current_runnable_exact_identities_and_respects_cap() {
    let changed_path = "engine/src/lib.rs";
    let input = affected_input(
        json!([changed_path]),
        json!([{"package_id": "engine", "path": changed_path, "relation": "changed-member"}]),
        json!({}),
        json!([
            {"binary_id": "engine::regression", "test_name": "module::related", "path": changed_path, "relation": "behavior-contract"},
            {"binary_id": "other::regression", "test_name": "module::related", "path": "docs/unchanged.md", "relation": "changed-test"},
            {"binary_id": "engine::regression", "test_name": "ignored_case", "path": changed_path, "relation": "changed-test"},
            {"binary_id": "engine::regression", "test_name": "filtered_case", "path": changed_path, "relation": "changed-test"},
            {"binary_id": "engine::regression", "test_name": "removed_case", "path": changed_path, "relation": "changed-test"}
        ]),
    );
    let inventory = serde_json::from_value(json!({
        "rust-suites": {
            "engine::regression": suite("engine::regression", "engine", json!({
                "module::related": case(false, "matches"),
                "module::other": case(false, "matches"),
                "ignored_case": case(true, "matches"),
                "filtered_case": case(false, "mismatch")
            })),
            "other::regression": suite("other::regression", "other", json!({
                "module::related": case(false, "matches")
            }))
        }
    }))
    .unwrap();

    let rows = plan(input.clone(), &inventory, 30);
    let exact = row(&rows, "engine::regression", "module::related");
    let package = row(&rows, "engine::regression", "module::other");
    let unknown = row(&rows, "other::regression", "module::related");
    assert!(exact.priority.unwrap() > package.priority.unwrap());
    assert!(exact.relevance.unwrap() > package.relevance.unwrap());
    assert_eq!(unknown.status, "unknown");
    assert_eq!(unknown.priority, None);
    assert_eq!(unknown.relevance, None);

    let cap = 4;
    let capped = plan(input, &inventory, cap);
    let capped_exact = row(&capped, "engine::regression", "module::related");
    let capped_package = row(&capped, "engine::regression", "module::other");
    assert_eq!(capped_exact.priority, Some(cap));
    assert!(capped_exact.priority.unwrap() > capped_package.priority.unwrap());
    let overlay = render_tool_config(&capped);
    assert!(overlay.contains("[[profile.default.overrides]]"));
    assert!(overlay.contains("binary_id(=engine::regression) & test(=module::related)"));
    assert!(overlay.contains("binary_id(=engine::regression) & test(=module::other)"));
    for stale in [
        "other::regression",
        "ignored_case",
        "filtered_case",
        "removed_case",
    ] {
        assert!(!overlay.contains(stale), "unexpected overlay term {stale}");
    }
    for (name, eligibility) in [
        ("ignored_case", "ignored"),
        ("filtered_case", "outside-filter"),
    ] {
        let row = row(&capped, "engine::regression", name);
        assert_eq!(row.eligibility, eligibility);
        assert_eq!(row.priority, None);
        assert_eq!(row.relevance, None);
    }
}

#[test]
fn exact_relationships_rank_tests_outside_the_package_graph() {
    let input = affected_input(
        json!(["engine/src/lib.rs"]),
        json!([{"package_id": "engine", "path": "engine/src/lib.rs", "relation": "changed-member"}]),
        json!({}),
        json!([{"binary_id": "client::regression", "test_name": "checks::contract", "path": "engine/src/lib.rs", "relation": "behavior-contract"}]),
    );
    let inventory = serde_json::from_value(json!({
        "rust-suites": {
            "client::regression": suite("client::regression", "client", json!({
                "checks::contract": case(false, "matches"),
                "checks::unrelated": case(false, "matches")
            }))
        }
    }))
    .unwrap();

    let rows = plan(input, &inventory, 30);
    let exact = row(&rows, "client::regression", "checks::contract");
    let unrelated = row(&rows, "client::regression", "checks::unrelated");
    assert_eq!(exact.eligibility, "selected");
    assert_eq!(unrelated.eligibility, "selected");
    assert!(exact.priority.is_some());
    assert_eq!(unrelated.priority, None);
}
