"""Run with python -m marketplace.sync_history; retry until the backlog is empty."""
import os
from datetime import datetime, timezone
from marketplace.db import Database
from marketplace.user_memory import Neo4jMemory, sync_purchases


def main():
    db = Database()
    uri = os.environ.get('USER_GRAPH_NEO4J_URI')
    if not uri: raise SystemExit('Set USER_GRAPH_NEO4J_URI and USER_GRAPH_NEO4J_PASSWORD')
    sink = Neo4jMemory(uri, os.environ.get('USER_GRAPH_NEO4J_USER', 'neo4j'),
                      os.environ['USER_GRAPH_NEO4J_PASSWORD'])
    try:
        sink.initialize()
        result = sync_purchases(db, sink, lambda: datetime.now(timezone.utc))
        print(result)
        if result['failed']: raise SystemExit(1)
    finally:
        sink.close()


if __name__ == '__main__': main()
