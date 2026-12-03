"""Print an alternative neo4j-admin CSV import command; does not execute it.

For a NEW, STOPPED database only. The notebook uses safe idempotent Bolt ingestion.
No overwrite flag is generated. Existing databases must not be overwritten.
"""
import shlex
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
args = ["neo4j-admin", "database", "import", "full", "--array-delimiter=;"]
args.extend("--nodes=" + str(p) for p in sorted((ROOT / "data/nodes").glob("*.csv")))
args.extend("--relationships=" + str(p) for p in sorted((ROOT / "data/relationships").glob("*.csv")))
args.append("neo4j")
print(shlex.join(args))
