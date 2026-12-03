"""Deterministic invocation of existing encoders/rerankers; no tool-using agent."""
import asyncio

from .eligibility import lexical_relevance


class LexicalMatcher:
    name = 'lexical-overlap-v1'

    async def score(self, request, offers):
        return [lexical_relevance(request, offer) for offer in offers]


class SemanticMatcher:
    """Inject already-loaded commerce.search encoder and reranker instances.

    Construction never loads or downloads weights. Raw cosine and reranker
    values remain separately labeled on each offer; relevance uses reranking.
    """
    name = 'semantic-reranker-v1'

    def __init__(self, encoder, reranker):
        self.encoder, self.reranker = encoder, reranker

    async def score(self, request, offers):
        if not offers:
            return []
        docs = [o.title + '. ' + ' '.join(o.attributes.values()) for o in offers]
        def compute():
            vectors = self.encoder.encode([request.text, *docs])
            cosine = vectors[1:] @ vectors[0]
            relevance = self.reranker.score(request.text, docs)
            return cosine, relevance
        cosine, relevance = await asyncio.to_thread(compute)
        if len(relevance) != len(offers):
            raise ValueError('Reranker result count does not match offers')
        for offer, raw, ranked in zip(offers, cosine, relevance):
            offer.scores.update(semantic_cosine=float(raw), reranker_relevance=float(ranked))
        return [float(r) for r in relevance]
