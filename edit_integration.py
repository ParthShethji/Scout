from pathlib import Path
p = Path('marketplace/user_graph.py')
s = p.read_text()
start = s.index('        requested = intent.raw_subcategory')
end = s.index('\n    def run(self, need', start)
s = s[:start] + '''        if intent.raw_filters.min_price is not None or intent.raw_filters.max_price is not None:
            raise ValueError('Parser returned a financial constraint; use structured limits')
        filters, _ = merge_constraints(intent.raw_filters, data.product_filters, 'IN')
        base = data.model_dump(exclude={'features', 'product_filters'})
        if filters.max_price is not None:
            base['limits']['max_amount'] = min(base['limits']['max_amount'], to_paise(filters.max_price))
        minimum = to_paise(filters.min_price) if filters.min_price is not None else 0
        maximum = to_paise(filters.max_price) if filters.max_price is not None else None
        if minimum > base['limits']['max_amount']: raise ValueError('Minimum price exceeds spending limit')
        public_filters = filters.model_copy(update={'min_price': None, 'max_price': None})
        # Explicit hard scalar fields participate in the shared seed contract too.
        hard = {k: v for k, v in data.hard_attributes.items() if k in ('brand', 'model', 'condition', 'color', 'product_family')}
        public_filters, _ = merge_constraints(public_filters, Filters(**hard), 'IN')
        intent = intent.model_copy(update={'raw_filters': public_filters})
        category = None
        if data.category_path:
            if data.category_path not in REVERSE_CATEGORIES: raise ValueError('Category has no marketplace mapping')
            category = REVERSE_CATEGORIES[data.category_path]
        features = list(dict.fromkeys(data.features + attributes_to_features(data.attributes)))
        graph = PublicCatalog([], data.buyer_id, category)
        runtime = ReActUserAgent(graph, SearchIndex(graph, self.encoder), FixedParser(intent), self.judge,
            self.reranker, self.taxonomy, self.controller, self.mode,
            tools_factory=partial(MemoryTools, memory=self.memory))
        request = CatalogRequest(user_id=data.buyer_id, query=query, category_id=category,
            filters=public_filters, required_attributes=features)
        outcome = asyncio.run(runtime.run(request, prepare_only=True))
        if outcome.seed is None or outcome.status == 'validation_failed':
            raise ValueError('Seed preparation failed: ' + outcome.message)
        prepared = outcome.seed
        category = prepared.provenance.get('category_id')
        base['category_path'] = CATEGORIES[category] if category else None
        for field in ('brand', 'model', 'condition', 'color'):
            value = getattr(prepared.filters, field)
            if value is not None: base['hard_attributes'][field] = value
        if any(base['hard_attributes'].get('brand', '').casefold() == b.casefold()
               for b in prepared.filters.excluded_brands): raise ValueError('Requested brand is excluded')
        meta = dict(version=2, category=category, intent=intent.model_dump(), seed=prepared.model_dump(),
                    gate_a=runtime.last_state.gate_a.model_dump(), preparation_trace=outcome.trace,
                    preparation_warnings=outcome.warnings, features=features, minimum_amount=minimum,
                    maximum_amount=maximum, product_family=prepared.filters.product_family,
                    excluded_brands=prepared.filters.excluded_brands)
        return NeedInput(**base), meta
''' + s[end:]
s = s.replace('constraints=intent.raw_constraints', 'filters=intent.raw_filters')
s = s.replace('outcome = asyncio.run(runtime.run(request))', '''prepared_seed = Seed.model_validate(meta['seed']) if meta.get('seed') else None
        prepared_gate = GateA.model_validate(meta['gate_a']) if meta.get('gate_a') else None
        outcome = asyncio.run(runtime.run(request, prepared_seed=prepared_seed, prepared_gate=prepared_gate))''')
s = s.replace("status=outcome.status, mode=self.mode, warnings=outcome.warnings, trace=outcome.trace,", "status=outcome.status, mode=self.mode, warnings=list(dict.fromkeys(meta.get('preparation_warnings', []) + outcome.warnings)), trace=meta.get('preparation_trace', []) + outcome.trace,\n            selection_version=2, search_scope=meta.get('category'),")
p.write_text(s)
