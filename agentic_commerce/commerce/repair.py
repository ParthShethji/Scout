"""Bounded field patches. The model proposes; code enforces scope and evidence."""
import re
from .models import Model, Filters
from pydantic import Field
from .pipeline import seed_query


class SeedPatch(Model):
    changes: dict[str, str | list[str] | float | None] = Field(default_factory=dict)


def apply_patch(state, patch, taxonomy, index):
    seed = state.seed.model_copy(deep=True)
    low = {k for k, v in state.gate_a.field_scores.items() if v < .6}
    q = state.request.query.casefold()
    changes = patch.changes if isinstance(patch, SeedPatch) else patch
    for field, value in changes.items():
        if field == 'search_text':
            if not low.intersection({'category', 'subcategory', 'search_text', 'searchable'}): continue
            if isinstance(value, str) and value.strip():
                seed.search_text = value[:1000]
                seed.provenance['search_text'] = 'model_repair'
        elif field in {'category', 'subcategory', 'category_id'}:
            if state.request.category_id or not low.intersection({'category', 'subcategory'}): continue
            # Category repair is an atomic parent/leaf pair, not arbitrary IDs.
            if field != 'category_id': continue
            if value is None:
                seed.category = seed.subcategory = None
            else:
                row = taxonomy.resolve(value)
                seed.category, seed.subcategory = row['category'], row['subcategory']
            seed.provenance.update(category='model_repair', subcategory='model_repair', category_id=value)
        elif field == 'attributes' and field in low and isinstance(value, list):
            # Preserve every requested feature; only canonicalize known synonyms.
            attrs, sources = [], {}
            for raw in state.intent.raw_attributes + state.request.required_attributes:
                try: name, source = index.resolve(raw, 'attribute')
                except ValueError: name, source = raw, 'unresolved_requested_attribute'
                attrs.append(name); sources[name] = source
            seed.attributes = sorted(set(attrs))
            seed.provenance['attributes'] = sources
            # Retain original requirements for missing-feature reporting; model
            # refinements enrich semantic search without becoming hard filters.
            refinements = [v.strip() for v in value if isinstance(v, str) and v.strip()][:12]
            seed.provenance['attribute_refinements'] = {'source': 'model_repair', 'values': refinements}
        elif field == 'preferred_attributes' and field in low and isinstance(value, list):
            available = {p.attribute: p.evidence for p in state.context.preferences if p.weight > 0}
            seed.preferred_attributes = [a for a in value if a in available]
            seed.provenance[field] = {a: available[a] for a in seed.preferred_attributes}
        elif field.startswith('filters.') and field in low:
            key = field.split('.', 1)[1]
            if key not in Filters.model_fields: continue
            current = getattr(seed.filters, key)
            explicit = getattr(state.request.filters, key)
            if explicit is not None and explicit != []: continue
            # Money/exclusions cannot be rewritten; unsupported parser scalars may
            # be corrected only to a value literally evidenced in the request.
            if key in {'min_price', 'max_price', 'excluded_brands'}: continue
            if key == 'brand' and current == 'Apple' and re.search(r'\b(iphone|ipad|macbook)\b', q): continue
            if key == 'model' and value is None and current and seed.filters.product_family and current.casefold() == seed.filters.product_family.casefold():
                seed.filters.model = None
                seed.provenance['filters'][key] = 'family_not_exact_model'
                continue
            if current and re.search(r'\b' + re.escape(str(current)) + r'\b', q, re.I): continue
            if value is not None and (not isinstance(value, str) or not re.search(r'\b' + re.escape(value) + r'\b', q, re.I)): continue
            seed.filters = Filters(**{**seed.filters.model_dump(), key: value})
            seed.provenance['filters'][key] = 'explicit_query_repair'
    seed.embedding = index.encoder.encode([seed_query(seed)])[0].tolist()
    return seed
