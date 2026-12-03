from pathlib import Path
from .graph import CSVGraph, Neo4jGraph
from .search import SearchIndex, SemanticEncoder, SmokeEncoder, Reranker, SmokeReranker
from .llm import OllamaParser, CLMJudge, SmokeParser, SmokeJudge
from .pipeline import UserAgent


def build(root, mode="live", graph_backend=None, embedding_device="cpu", classifier_model=None, engine="react", controller=None):
    root = Path(root)
    if mode not in ("live", "smoke"): raise ValueError("mode must be live or smoke")
    graph_backend = graph_backend or ("neo4j" if mode == "live" else "csv")
    if graph_backend not in ("neo4j", "csv"): raise ValueError("Unknown graph backend")
    graph = Neo4jGraph(root / "data") if graph_backend == "neo4j" else CSVGraph(root / "data")
    if graph_backend == "neo4j": graph.import_csv()
    if engine == "react":
        from .taxonomy import HierarchicalGraph
        graph = HierarchicalGraph(graph)
    encoder = SemanticEncoder(embedding_device) if mode == "live" else SmokeEncoder()
    index = SearchIndex(graph, encoder, root / "cache")
    parser = OllamaParser() if mode == "live" else SmokeParser()
    judge = CLMJudge(model=classifier_model) if mode == "live" else SmokeJudge()
    reranker = Reranker(embedding_device) if mode == "live" else SmokeReranker()
    if engine == "pipeline":
        return UserAgent(graph, index, parser, judge, reranker, mode=mode)
    if engine != "react": raise ValueError("engine must be react or pipeline")
    from .react_controller import ReActController, ScriptedController
    from .react_agent import ReActUserAgent
    from .taxonomy import Taxonomy
    taxonomy = Taxonomy(encoder, root / "data/taxonomy.json")
    controller = controller or (ReActController() if mode == "live" else ScriptedController())
    return ReActUserAgent(graph, index, parser, judge, reranker, taxonomy, controller, mode, root / "outputs/checkpoints")
