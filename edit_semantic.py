from pathlib import Path

root = Path(__file__).parent
commerce = root / 'agentic_commerce/commerce'
for path in commerce.glob('*.py'):
    if path.name == 'models.py': continue
    s = path.read_text()
    s = s.replace('.constraints', '.filters').replace('.raw_constraints', '.raw_filters')
    s = s.replace('raw_constraints=', 'raw_filters=').replace('constraints=constraints', 'filters=constraints')
    s = s.replace('"constraints"', '"filters"').replace('"request_constraints"', '"request_filters"')
    s = s.replace('constraints.', 'filters.').replace('tev_relevance=', 'classifier_relevance=')
    path.write_text(s)

p = commerce / 'pipeline.py'
s = p.read_text()
start = s.index('    if not out["region"]:')
end = s.index('    try: return Constraints', start)
s = s[:start] + s[end:]
s = s.replace('parts = [seed.category,', 'parts = [seed.search_text, seed.category,')
s = s.replace('c.brand, c.model,', 'c.brand, c.product_family, c.model,')
s = s.replace('Region and currency may use the labeled defaults.', 'Region IN and currency INR are service metadata, never filters.')
p.write_text(s)

p = commerce / 'llm.py'
s = p.read_text().replace('import json', 'import json\nimport os', 1)
s = s.replace('class TevJudge:', 'class CLMJudge:').replace('name = "tev1:0.8b"', 'name = "clm-latest"')
s = s.replace('def __init__(self, base_url="http://127.0.0.1:11434", model="tev1:0.8b", transport=None):', 'def __init__(self, base_url=None, model=None, transport=None):\n        base_url = base_url or os.environ.get("CLM_BASE_URL", "http://127.0.0.1:8700")\n        model = model or os.environ.get("CLM_MODEL", "clm-latest")')
s = s.replace('Tev', 'CLM').replace('tev', 'clm')
s = s.replace(', "keep_alive": "5m"', '')
s = s.replace('Supported hard fields: min_price, max_price, currency, region, brand, model, condition, color,', 'Supported optional filters: min_price, max_price, brand, model, product_family, condition, color,')
s = s.replace('Do not invent a category.', 'If taxonomy is unknown, describe the product meaning; do not fabricate a canonical ID.')
s = s.replace('Use region ISO codes IN/US/GB when stated.', 'The service region is IN; region is not a filter.')
s = s.replace('Currency INR only when specified or implied by rupees/₹.', 'Prices are in INR; currency is not a filter.')
s = s.replace('    async def parse(self, query, feedback=None):\n        from pydantic_ai.usage', '    async def parse(self, query, feedback=None):\n        from .runtime import activate_phase\n        await activate_phase("shopper")\n        from pydantic_ai.usage')
s = s.replace('        q = query.casefold()', '        q = query.casefold()')
s = s.replace('        c = {}', '        c = {}\n        if re.search(r"\\biphone\\b", q): c.update(brand="Apple", product_family="iPhone")', 1)
s = s.replace('    async def judge(self, state, questions):\n        #', '    async def judge(self, state, questions):\n        from .runtime import activate_phase\n        await activate_phase("classifier")\n        #', 1)
s += '\n# Legacy import alias; live requests now use the CLM endpoint.\nTevJudge = CLMJudge\n'
p.write_text(s)

p = commerce / 'factory.py'
s = p.read_text().replace('TevJudge', 'CLMJudge').replace('tev_model="tev1:0.8b"', 'classifier_model=None').replace('CLMJudge(model=tev_model)', 'CLMJudge(model=classifier_model)')
p.write_text(s)

p = commerce / 'search.py'
s = p.read_text().replace('if p["category"] != seed.category:', 'if seed.category and p["category"] != seed.category:')
s = s.replace('["currency", "brand", "model", "condition", "color"]', '["brand", "model", "condition", "color"]')
s = s.replace('    if p["brand"].casefold()', '    if c.product_family and not re.search(r"\\b" + re.escape(c.product_family) + r"(?:\\b|\\d)", p["model"], re.I): return False\n    if p["brand"].casefold()', 1)
s = s.replace('strategy="hybrid"', 'strategy="semantic"')
s = s.replace('eligible = set(self.structured["category", seed.category.casefold()])', 'eligible = set(self.structured["category", seed.category.casefold()]) if seed.category else set(range(len(self.products)))')
s = s.replace('for field in ["brand", "model", "condition", "color", "currency"]:', 'for field in ["brand", "model", "condition", "color"]:')
s = s.replace('(-len(set(seed.attributes) & set(self.products[allowed[i]]["attributes"])), -rrf[i],', '(-float(semantic[i]) if strategy == "semantic" else -rrf[i], -len(set(seed.attributes) & set(self.products[allowed[i]]["attributes"])),')
s = s.replace('retrieval_score=float(rrf[i])', 'retrieval_score=float(semantic[i] if strategy == "semantic" else rrf[i])')
s = s.replace('self.bm25 = BM25Okapi([tokens(d) for d in self.documents])', 'self.bm25 = BM25Okapi([tokens(d) or ["empty"] for d in self.documents]) if self.documents else None')
s = s.replace('vec @ self.encoder.encode([raw])[0]', 'vec @ self.encoder.encode([raw])[0]')
s = s.replace('if raw and self.encoder.semantic:', 'if raw and self.encoder.semantic and len(rows):')
p.write_text(s)

p = commerce / 'confidence.py'
s = p.read_text().replace('category_ok = c.category == seed.category and', 'category_ok = (not seed.category or c.category == seed.category) and')
s = s.replace('(-c.confidence, -c.semantic_fit,', '(-c.semantic_fit, -c.confidence,')
p.write_text(s)
