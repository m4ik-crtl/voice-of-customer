"""voc_rag: componentes reutilizados pelos notebooks 05 (pipeline RAG) e 06 (avaliação).

- llm.py   -> cliente Gemini com rotação de modelos, retry e cooldown
- busca.py -> normalização/tokenização em português, BM25, busca vetorial com filtros,
              fusão híbrida (Reciprocal Rank Fusion) e re-ranking com cross-encoder
"""
