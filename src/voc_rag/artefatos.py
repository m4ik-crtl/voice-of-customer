"""Carregamento dos artefatos gerados pelo notebook 04 e montagem dos componentes (buscador, LLM, pipeline)."""
import os
import shutil

import pandas as pd

EMBED_MODEL_NAME = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
RERANKER_PADRAO = "cross-encoder/mmarco-mMiniLMv2-L12-H384-v1"
MODELOS_PADRAO = ["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-3.5-flash-lite"]
ARQ_INDEX, ARQ_META = "reviews_faiss.index", "reviews_metadata.parquet"


def carregar_artefatos(pasta: str = "/Volumes/workspace/gold/rag_artifacts"):
    """Lê o índice FAISS e os metadados (Volume do Unity Catalog; /tmp/rag_olist como alternativa).
    Devolve (df_docs, E) com E = matriz de embeddings normalizados (n, 384)."""
    import faiss
    origem = next((p for p in [pasta, "/tmp/rag_olist"]
                   if os.path.exists(os.path.join(p, ARQ_INDEX)) and os.path.exists(os.path.join(p, ARQ_META))), None)
    if origem is None:
        raise FileNotFoundError(f"Artefatos não encontrados em {pasta}: execute o notebook 04_embeddings_e_faiss primeiro.")
    local = "/tmp/rag_olist_local"            # copia para disco local: leitura do FAISS em FUSE pode ser lenta
    os.makedirs(local, exist_ok=True)
    for arq in [ARQ_INDEX, ARQ_META]:
        shutil.copy2(os.path.join(origem, arq), os.path.join(local, arq))
    index = faiss.read_index(os.path.join(local, ARQ_INDEX))
    df_docs = pd.read_parquet(os.path.join(local, ARQ_META)).reset_index(drop=True)
    if index.ntotal != len(df_docs):
        raise ValueError("Índice e metadados com tamanhos diferentes: execute o notebook 04 novamente.")
    E = index.reconstruct_n(0, index.ntotal).astype("float32")
    print(f"✅ Artefatos de {origem}: {index.ntotal:,} vetores")
    return df_docs, E


def montar_componentes(pasta_artefatos: str, estrategia: str = "hibrida_rerank", modelos: list = None,
                       intervalo_min_s: float = 4.2, spark=None, config=None):
    """Monta buscador, cliente Gemini (se houver GEMINI_API_KEY no ambiente) e pipeline."""
    from sentence_transformers import CrossEncoder, SentenceTransformer

    from .busca import BuscadorVoC
    from .llm import GeminiRotativo
    from .pipeline import ConfigPipeline, PipelineVoC

    df_docs, E = carregar_artefatos(pasta_artefatos)
    embed_model = SentenceTransformer(EMBED_MODEL_NAME)
    reranker = CrossEncoder(RERANKER_PADRAO) if estrategia == "hibrida_rerank" else None
    buscador = BuscadorVoC(df_docs, E, embed_model, reranker=reranker)
    chave = os.environ.get("GEMINI_API_KEY", "").strip()
    llm = GeminiRotativo(chave, modelos or MODELOS_PADRAO, timeout_s=30, cooldown_s=300, rodadas=2,
                         intervalo_min_s=intervalo_min_s) if chave else None
    cfg = config or ConfigPipeline(estrategia_busca=estrategia)
    cfg.estrategia_busca = estrategia
    pipeline = PipelineVoC(df_docs, buscador, llm=llm, config=cfg, spark=spark)
    print(f"✅ Buscador {estrategia} (BM25 com {len(buscador.bm25.vocab):,} termos) | "
          f"LLM: {' → '.join(llm.modelos) if llm else 'sem chave → modo extrativo'}")
    return {"df_docs": df_docs, "E": E, "embed_model": embed_model, "buscador": buscador, "llm": llm, "pipeline": pipeline}
