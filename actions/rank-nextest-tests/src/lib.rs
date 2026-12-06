use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, VecDeque};

const MAX_PRIORITY: u8 = 30;

#[derive(Debug, Deserialize, PartialEq, Eq)]
pub struct Source {
    pub merge: String,
    pub base: String,
    pub tree: String,
}

impl Source {
    pub fn is_complete(&self) -> bool {
        [&self.merge, &self.base, &self.tree]
            .iter()
            .all(|id| id.len() == 40 && id.bytes().all(|b| b.is_ascii_hexdigit()))
    }
}

#[derive(Deserialize)]
pub struct Affected {
    version: u8,
    pub source: Source,
    changed_paths: BTreeSet<String>,
    roots: Vec<Root>,
    dependents: BTreeMap<String, BTreeSet<String>>,
    #[serde(default)]
    evidence: Vec<Evidence>,
}

#[derive(Deserialize)]
struct Root {
    package_id: String,
    path: String,
    relation: RootRelation,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Eq, PartialOrd, Ord)]
#[serde(rename_all = "kebab-case")]
enum RootRelation {
    DeclaredInput,
    ChangedMember,
}

#[derive(Deserialize)]
struct Evidence {
    binary_id: String,
    test_name: String,
    path: String,
    relation: CaseRelation,
}

#[derive(Clone, Copy, Deserialize)]
#[serde(rename_all = "kebab-case")]
enum CaseRelation {
    ChangedTest,
    BehaviorContract,
    OwningModule,
    IntegrationNeighbor,
}

impl CaseRelation {
    fn weight(self) -> (u8, u8) {
        match self {
            Self::ChangedTest => (30, 100),
            Self::BehaviorContract => (25, 85),
            Self::OwningModule | Self::IntegrationNeighbor => (20, 70),
        }
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case")]
pub struct Inventory {
    rust_suites: BTreeMap<String, Suite>,
}

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case")]
struct Suite {
    binary_id: String,
    package_id: String,
    testcases: BTreeMap<String, TestCase>,
}

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case")]
struct TestCase {
    ignored: bool,
    filter_match: FilterMatch,
}

#[derive(Deserialize)]
struct FilterMatch {
    status: String,
}

#[derive(Clone, Copy)]
struct Route<'a> {
    root: &'a Root,
    hops: usize,
}

fn package_routes(affected: &Affected) -> BTreeMap<&str, Route<'_>> {
    let mut routes = BTreeMap::new();
    let mut roots: Vec<_> = affected.roots.iter().collect();
    roots.sort_by(|a, b| {
        (a.relation, &a.package_id, &a.path).cmp(&(b.relation, &b.package_id, &b.path))
    });
    for root in roots {
        if affected.changed_paths.contains(&root.path) {
            routes
                .entry(root.package_id.as_str())
                .or_insert(Route { root, hops: 0 });
        }
    }

    let mut pending: VecDeque<_> = routes.keys().copied().collect();
    while let Some(package) = pending.pop_front() {
        let previous = routes[package];
        if let Some(dependents) = affected.dependents.get(package) {
            for dependent in dependents {
                if let std::collections::btree_map::Entry::Vacant(entry) =
                    routes.entry(dependent.as_str())
                {
                    entry.insert(Route {
                        root: previous.root,
                        hops: previous.hops + 1,
                    });
                    pending.push_back(dependent.as_str());
                }
            }
        }
    }
    routes
}

#[derive(Serialize)]
pub struct PlanRow {
    pub binary_id: String,
    pub test_name: String,
    pub eligibility: &'static str,
    pub status: &'static str,
    pub priority: Option<u8>,
    pub relevance: Option<u8>,
    pub reason: Option<Reason>,
}

#[derive(Serialize)]
pub struct Reason {
    relation: &'static str,
    changed_path: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    source_package: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    hops: Option<usize>,
}

impl CaseRelation {
    fn name(self) -> &'static str {
        match self {
            Self::ChangedTest => "changed-test",
            Self::BehaviorContract => "behavior-contract",
            Self::OwningModule => "owning-module",
            Self::IntegrationNeighbor => "integration-neighbor",
        }
    }
}

fn can_render(value: &str, binary: bool) -> bool {
    !value.is_empty()
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"_.:@-".contains(&b) || (binary && b == b'/'))
}

/// Rank only the cases selected by the caller's existing ordinary test invocation.
pub fn build_plan(
    affected: &Affected,
    inventory: &Inventory,
    priority_cap: u8,
) -> Result<Vec<PlanRow>, String> {
    if affected.version != 1 || !affected.source.is_complete() || priority_cap > MAX_PRIORITY {
        return Err("unsupported plan version, source identity or priority cap".into());
    }
    let routes = package_routes(affected);
    let mut exact = BTreeMap::<(&str, &str), &Evidence>::new();
    for item in &affected.evidence {
        if !affected.changed_paths.contains(&item.path) {
            continue;
        }
        let previous = exact
            .entry((&item.binary_id, &item.test_name))
            .or_insert(item);
        if (
            item.relation.weight(),
            std::cmp::Reverse(item.relation.name()),
            std::cmp::Reverse(&item.path),
        ) > (
            previous.relation.weight(),
            std::cmp::Reverse(previous.relation.name()),
            std::cmp::Reverse(&previous.path),
        ) {
            *previous = item;
        }
    }

    let mut rows = BTreeMap::new();
    for suite in inventory.rust_suites.values() {
        for (name, test) in &suite.testcases {
            let key = (suite.binary_id.as_str(), name.as_str());
            let eligibility = if test.ignored {
                "ignored"
            } else if test.filter_match.status != "matches" {
                "outside-filter"
            } else {
                "selected"
            };
            let mut row = PlanRow {
                binary_id: suite.binary_id.clone(),
                test_name: name.clone(),
                eligibility,
                status: "unknown",
                priority: None,
                relevance: None,
                reason: None,
            };
            if eligibility == "selected"
                && priority_cap > 0
                && can_render(key.0, true)
                && can_render(key.1, false)
            {
                if let Some(item) = exact.get(&key) {
                    let (priority, relevance) = item.relation.weight();
                    row.status = "ranked";
                    row.priority = Some(priority);
                    row.relevance = Some(relevance);
                    row.reason = Some(Reason {
                        relation: item.relation.name(),
                        changed_path: item.path.clone(),
                        source_package: None,
                        hops: None,
                    });
                } else if let Some(route) = routes.get(suite.package_id.as_str()) {
                    let (relation, priority, relevance) = match (route.hops, route.root.relation) {
                        (0, RootRelation::DeclaredInput) => ("declared-input", 20, 70),
                        (0, RootRelation::ChangedMember) => ("changed-member", 15, 55),
                        (hops, _) => (
                            "reverse-dependency",
                            11usize.saturating_sub(hops).max(1) as u8,
                            40usize.saturating_sub(hops).max(1) as u8,
                        ),
                    };
                    row.status = "ranked";
                    row.priority = Some(priority);
                    row.relevance = Some(relevance);
                    row.reason = Some(Reason {
                        relation,
                        changed_path: route.root.path.clone(),
                        source_package: Some(route.root.package_id.clone()),
                        hops: Some(route.hops),
                    });
                }
            }
            if rows.insert(key, row).is_some() {
                return Err(format!("duplicate Nextest identity {key:?}"));
            }
        }
    }

    if priority_cap < MAX_PRIORITY {
        let tiers: BTreeSet<_> = rows.values().filter_map(|row| row.priority).collect();
        let mut bounded = [0; MAX_PRIORITY as usize + 1];
        let mut ceiling = priority_cap;
        for tier in tiers.into_iter().rev() {
            let priority = tier.min(ceiling);
            bounded[usize::from(tier)] = priority;
            // Leave room for the next lower tier until only priority 1 remains.
            ceiling = priority.saturating_sub(1).max(1);
        }
        for row in rows.values_mut() {
            if let Some(priority) = &mut row.priority {
                *priority = bounded[usize::from(*priority)];
            }
        }
    }
    Ok(rows.into_values().collect())
}

/// Append this as the last Nextest tool config to preserve repository overrides.
pub fn render_tool_config(rows: &[PlanRow]) -> String {
    let mut priorities = BTreeMap::new();
    for row in rows {
        if let Some(priority) = row.priority {
            priorities
                .entry(priority)
                .or_insert_with(Vec::new)
                .push(format!(
                    "(binary_id(={}) & test(={}))",
                    row.binary_id, row.test_name
                ));
        }
    }
    let mut config = String::new();
    for (priority, tests) in priorities.into_iter().rev() {
        for chunk in tests.chunks(64) {
            config.push_str(&format!(
                "[[profile.default.overrides]]\nfilter = '{}'\npriority = {priority}\n\n",
                chunk.join(" | ")
            ));
        }
    }
    config
}
