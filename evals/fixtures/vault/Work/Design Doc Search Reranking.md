# Design Doc: Search Reranking

Problem: lexical ranking puts long documents first.
Proposal: rerank the top 40 hybrid candidates with a cross-encoder.
Budget: 150 ms on GPU, fallback to fused order if the reranker is down.
Rejected alternative: learning-to-rank, needs click data we don't have.
