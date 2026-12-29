import csv
import json
import argparse
import time
from collections import Counter
from pathlib import Path

try:  # central config loads the repo-root .env on import
    from config import settings
except ImportError:  # pragma: no cover
    from backend.config import settings

NEO4J_URI = settings.neo4j_uri
NEO4J_USER = settings.neo4j_user
NEO4J_PASSWORD = settings.neo4j_password

GDS_GRAPH_NAME = "call_graph"

def get_driver():
    # Imported here, not at module scope, so this module stays importable when
    # the neo4j package is absent — the CLUSTERING_BACKEND=networkx path needs
    # format_clusters() from here but never opens a driver.
    from neo4j import GraphDatabase

    return GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))


def wait_for_neo4j(driver, retries=10, delay=3):
    """Poll until Neo4j accepts connections."""
    print("Waiting for Neo4j to be ready...", end="", flush=True)
    for i in range(retries):
        try:
            with driver.session() as s:
                s.run("RETURN 1")
            print(" ready!\n")
            return
        except Exception:
            print(".", end="", flush=True)
            time.sleep(delay)
    raise RuntimeError("Neo4j did not become ready in time. Is Docker running?")

def clear_graph(session):
    print("Clearing existing graph data...")
    session.run("MATCH (n) DETACH DELETE n")


def ensure_function_index(session):
    """
    Index Function.name so the per-row MERGE in load_edges can do an
    index lookup instead of a full label scan. Without this, loading
    scales O(n^2) with the number of functions instead of ~O(n).
    """
    session.run(
        "CREATE INDEX function_name_idx IF NOT EXISTS FOR (f:Function) ON (f.name)"
    )


def load_edges(session, csv_path: str):
    """
    Read edges.csv and create (:Function)-[:CALLS]->(:Function) in Neo4j.
    Uses MERGE so re-running is safe (idempotent).
    """
    print(f"Loading edges from {csv_path}...")
    ensure_function_index(session)

    with open(csv_path, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    total = len(rows)
    batch_size = 500

    for i in range(0, total, batch_size):
        batch = rows[i : i + batch_size]
        session.run(
            """
            UNWIND $rows AS row
            MERGE (caller:Function {name: row.caller_function, module: row.caller_module})
            MERGE (callee:Function {name: row.callee_function,
                                    module: coalesce(row.callee_module, 'external')})
            MERGE (caller)-[:CALLS]->(callee)
            """,
            rows=batch,
        )
        print(f"  Loaded {min(i + batch_size, total)}/{total} edges...")

    print(f"Done — {total} edges loaded.\n")

def drop_gds_graph_if_exists(session):
    result = session.run(
        "CALL gds.graph.exists($name) YIELD exists",
        name=GDS_GRAPH_NAME,
    )
    if result.single()["exists"]:
        print(f"Dropping existing GDS projection '{GDS_GRAPH_NAME}'...")
        session.run(
            "CALL gds.graph.drop($name) YIELD graphName",
            name=GDS_GRAPH_NAME,
        )


def project_gds_graph(session):
    """
    Create an in-memory GDS graph projection from the Neo4j data.
    This is required before running any GDS algorithm.
    """
    print(f"Projecting GDS graph '{GDS_GRAPH_NAME}'...")
    session.run(
        """
        CALL gds.graph.project(
        $name,
        'Function',
        'CALLS'
        )
        """,
        name=GDS_GRAPH_NAME,
    )
    print("Projection ready.\n")

def run_louvain(session):
    """
    Run Louvain Modularity community detection.
    Writes communityId back onto each Function node.
    """
    print("Running Louvain community detection...")
    session.run(
        """
        CALL gds.louvain.write(
        $name,
        { writeProperty: 'communityId' }
        )
        """,
        name=GDS_GRAPH_NAME,
    )
    print("Louvain complete — communityId written to all nodes.\n")

def read_clusters(session) -> dict:
    """
    Group Function nodes by their communityId.
    Filter out pure 'external' nodes (stdlib/third-party calls).
    """
    result = session.run(
        """
        MATCH (f:Function)
        WHERE f.module <> 'external'
        RETURN f.communityId AS community,
        f.name        AS function,
        f.module      AS module
        ORDER BY community, module, function
        """
    )

    clusters: dict[int, list[dict]] = {}
    for record in result:
        cid = record["community"]
        if cid not in clusters:
            clusters[cid] = []
        clusters[cid].append({
            "function": record["function"],
            "module":   record["module"],
        })

    return clusters


def _top_level(member: dict) -> tuple[str, str]:
    """(module, outermost class or function): "billing.Invoice.total" -> ("billing", "Invoice")"""
    name = member["function"][len(member["module"]) + 1:]
    return member["module"], name.split(".")[0]


def _keep_classes_whole(raw: dict) -> dict:
    """
    Move the methods of each class into the cluster that already has most of
    them. They share the object's data, so they cannot run as separate services.
    The same goes for functions nested in another function.
    """
    homes: dict[tuple[str, str], Counter] = {}
    for cid, members in raw.items():
        for member in members:
            homes.setdefault(_top_level(member), Counter())[cid] += 1

    whole: dict = {}
    for members in raw.values():
        for member in members:
            home = homes[_top_level(member)].most_common(1)[0][0]
            whole.setdefault(home, []).append(member)
    for members in whole.values():
        members.sort(key=lambda m: (m["module"], m["function"]))
    return whole


def format_clusters(raw: dict) -> dict:
    """
    Rename clusters to friendly names and add summary stats.
    Largest clusters first.
    """
    raw = _keep_classes_whole(raw)
    sorted_clusters = sorted(raw.items(), key=lambda x: len(x[1]), reverse=True)

    output = {}
    for i, (cid, members) in enumerate(sorted_clusters):
        # Guess a label from the most common module in the cluster
        modules = [m["module"].split(".")[0] for m in members]
        dominant = max(set(modules), key=modules.count)

        output[f"cluster_{i}"] = {
            "suggested_service": dominant,
            "community_id": cid,
            "size": len(members),
            "members": members,
        }

    return output


def print_summary(clusters: dict):
    print("=" * 55)
    print("  MICROSERVICE CLUSTER SUMMARY")
    print("=" * 55)
    for name, data in clusters.items():
        print(f"\n  {name}  ->  suggested service: '{data['suggested_service']}'")
        print(f"  {data['size']} functions:")
        for m in data["members"]:
            print(f"    - {m['function']}")
    print("\n" + "=" * 55)

def main():
    parser = argparse.ArgumentParser(
        description="Phase 2: Load call graph into Neo4j and detect microservice clusters."
    )
    parser.add_argument(
        "--csv",
        default="../import/edges.csv",
        help="Path to edges.csv from Phase 1 (default: ../import/edges.csv)",
    )
    parser.add_argument(
        "--output",
        default="../import/clusters.json",
        help="Where to write clusters.json (default: ../import/clusters.json)",
    )
    parser.add_argument(
        "--keep",
        action="store_true",
        help="Skip clearing the graph (useful if re-running Louvain only)",
    )
    args = parser.parse_args()

    if not Path(args.csv).exists():
        print(f"ERROR: edges.csv not found at {args.csv}")
        print("Run Phase 1 first:  python extract_edges.py <repo> --output-dir ../import")
        return

    driver = get_driver()

    with driver.session() as session:
        wait_for_neo4j(driver)

        if not args.keep:
            clear_graph(session)

        load_edges(session, args.csv)
        drop_gds_graph_if_exists(session)
        project_gds_graph(session)
        run_louvain(session)

        raw_clusters = read_clusters(session)

    driver.close()

    clusters = format_clusters(raw_clusters)
    print_summary(clusters)

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(clusters, f, indent=2)

    print(f"\nclusters.json written to {out_path}")
    print("Next step -> Phase 3: extract each cluster into a FastAPI microservice.")


if __name__ == "__main__":
    main()
