"""Estratégias de recuperação usadas pelo pipeline RAG e comparadas no notebook 06.

- "vetorial":        similaridade de cosseno entre o embedding da consulta e os embeddings dos documentos
- "bm25":            busca lexical BM25 (Okapi) sobre o comentário, com tokens normalizados e radicalizados
- "hibrida":         fusão dos dois rankings por Reciprocal Rank Fusion (RRF, k=60)
- "hibrida_rerank":  candidatos da híbrida reordenados por um cross-encoder multilíngue

Todas as estratégias aplicam os filtros de metadados ANTES de ranquear e removem textos repetidos
(ex.: dezenas de "Recomendo") do resultado final.
"""
import re
import time
import unicodedata
from collections import Counter

import numpy as np
from scipy import sparse

ESTRATEGIAS = ["vetorial", "bm25", "hibrida", "hibrida_rerank"]
STATUS_VALIDOS = ["no_prazo", "atrasado", "nao_entregue", "cancelado"]

# Stopwords sem acento (o texto é normalizado antes). "nao", "nunca", "sem" e "nada" foram mantidas de propósito:
# negação muda o sentido de uma avaliação ("chegou" x "não chegou").
STOPWORDS_PT = set("""
a ao aos aquela aquelas aquele aqueles aquilo as ate com como da das de dela delas dele deles depois do dos
e ela elas ele eles em entre era eram essa essas esse esses esta estas este estes eu foi fomos for foram
fosse fossem fui ha isso isto ja la lhe lhes mas me mesmo meu meus minha minhas muito muita muitos muitas
na nas no nos nossa nossas nosso nossos num numa o os ou para pela pelas pelo pelos por pra qual quando que
quem se seja ser seu seus sua suas so tambem te tem tinha tu tua tuas um uma umas uns voce voces vos e
estou esta estava estao sao ter tenho tive teve isso aqui ai entao pois porque
""".split())


def normalizar_texto(t: str) -> str:
    """Minúsculas, sem acentos, sem pontuação e espaços simples."""
    t = unicodedata.normalize("NFKD", str(t).lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]+", " ", re.sub(r"\s+", " ", t)).strip()


try:
    import snowballstemmer
    _STEMMER = snowballstemmer.stemmer("portuguese")
except ImportError:  # sem stemmer, o BM25 funciona com as palavras inteiras
    _STEMMER = None


def tokenizar(t: str) -> list:
    tokens = [w for w in normalizar_texto(t).split() if len(w) > 1 and w not in STOPWORDS_PT]
    return _STEMMER.stemWords(tokens) if _STEMMER else tokens


class BM25:
    """BM25 Okapi vetorizado com matriz esparsa (uma coluna por termo)."""

    def __init__(self, textos, k1: float = 1.2, b: float = 0.75):
        docs = [tokenizar(t) for t in textos]
        self.vocab, linhas, colunas, valores = {}, [], [], []
        for i, d in enumerate(docs):
            for termo, freq in Counter(d).items():
                j = self.vocab.setdefault(termo, len(self.vocab))
                linhas.append(i); colunas.append(j); valores.append(freq)
        n = len(docs)
        linhas, colunas = np.array(linhas), np.array(colunas)
        tf = np.array(valores, dtype=np.float32)
        dl = np.array([len(d) for d in docs], dtype=np.float32)
        avgdl = float(dl.mean()) if n else 1.0
        df = np.bincount(colunas, minlength=len(self.vocab))
        self.idf = np.log(1 + (n - df + 0.5) / (df + 0.5)).astype(np.float32)
        peso = self.idf[colunas] * tf * (k1 + 1) / (tf + k1 * (1 - b + b * dl[linhas] / avgdl))
        self.W = sparse.csc_matrix((peso, (linhas, colunas)), shape=(n, len(self.vocab)), dtype=np.float32)
        self.n = n

    def pontuar(self, consulta: str) -> np.ndarray:
        termos = sorted({self.vocab[t] for t in tokenizar(consulta) if t in self.vocab})
        if not termos:
            return np.zeros(self.n, dtype=np.float32)
        return np.asarray(self.W[:, termos].sum(axis=1)).ravel()


class BuscadorVoC:
    def __init__(self, df_docs, E, embed_model, reranker=None, coluna_texto="texto_completo"):
        self.df = df_docs.reset_index(drop=True)
        self.E = E
        self.embed_model = embed_model
        self.reranker = reranker
        self.textos = self.df[coluna_texto].fillna("").astype(str).tolist()
        self.texto_norm = np.array([normalizar_texto(t) for t in self.textos], dtype=object)
        self.notas = self.df["review_score"].astype(int).to_numpy()
        self.cats = self.df["categoria_principal"].fillna("").astype(str).to_numpy()
        if "status_entrega" in self.df.columns:
            self.status = self.df["status_entrega"].fillna("nao_entregue").astype(str).to_numpy()
        else:  # artefatos de versão antiga do notebook 04
            atraso = self.df["entregue_com_atraso"].fillna(False).astype(bool).to_numpy()
            self.status = np.where(atraso, "atrasado", "no_prazo")
        if "ano_mes_compra" in self.df.columns:
            anos = self.df["ano_mes_compra"].astype(str).str[:4]
            self.ano = np.array([int(a) if a.isdigit() else 0 for a in anos])
        else:
            self.ano = np.zeros(len(self.df), dtype=int)
        t0 = time.time()
        self.bm25 = BM25(self.textos)
        self.ms_indexacao_bm25 = int((time.time() - t0) * 1000)

    # ------------------------------------------------------------------ filtros
    def mascara(self, nota_min=1, nota_max=5, categoria="", status_entrega="", ano_compra=0):
        m = (self.notas >= nota_min) & (self.notas <= nota_max)
        if categoria:
            m &= (self.cats == categoria)
        if status_entrega:
            m &= (self.status == status_entrega)
        if ano_compra:
            m &= (self.ano == ano_compra)
        return m

    # ------------------------------------------------------------------ rankings
    def _ranking_denso(self, q_vec, idx):
        sims = self.E[idx] @ q_vec
        ordem = np.argsort(-sims)
        return idx[ordem], sims[ordem]

    def _ranking_bm25(self, consulta, idx):
        s = self.bm25.pontuar(consulta)[idx]
        ordem = np.argsort(-s, kind="stable")
        ordem = ordem[s[ordem] > 0]          # só documentos que compartilham algum termo com a consulta
        return idx[ordem], s[ordem]

    def _dedup(self, indices, limite):
        vistos, saida = set(), []
        for i in indices:
            chave = self.texto_norm[i]
            if chave in vistos:
                continue
            vistos.add(chave)
            saida.append(int(i))
            if len(saida) >= limite:
                break
        return saida

    def buscar(self, consulta, filtros=None, k=8, estrategia="hibrida", pool=30, k_rrf=60):
        """Devolve (resultados, info). Cada resultado: dict com idx, posicao e scores de cada etapa."""
        if estrategia not in ESTRATEGIAS:
            raise ValueError(f"estratégia inválida: {estrategia}")
        filtros = filtros or {}
        t0 = time.time()
        idx = np.where(self.mascara(**filtros))[0]
        info = {"estrategia": estrategia, "n_candidatos_filtro": int(len(idx)), "ms_rerank": 0}
        if len(idx) == 0:
            info["ms"] = int((time.time() - t0) * 1000)
            return [], info

        q_vec = self.embed_model.encode([consulta], normalize_embeddings=True, convert_to_numpy=True)[0].astype("float32")
        sim_por_idx = {}
        bm25_por_idx = {}

        if estrategia in ("vetorial", "hibrida", "hibrida_rerank"):
            r_denso, s_denso = self._ranking_denso(q_vec, idx)
            r_denso = self._dedup(r_denso, pool if estrategia != "vetorial" else k)
            sim_por_idx = {i: float(self.E[i] @ q_vec) for i in r_denso}
        if estrategia in ("bm25", "hibrida", "hibrida_rerank"):
            r_bm25, s_bm25 = self._ranking_bm25(consulta, idx)
            mapa = dict(zip(r_bm25[: pool * 5].tolist(), s_bm25[: pool * 5].tolist()))
            r_bm25 = self._dedup(r_bm25, pool if estrategia != "bm25" else k)
            bm25_por_idx = {i: float(mapa.get(i, 0.0)) for i in r_bm25}

        if estrategia == "vetorial":
            final = r_denso[:k]
        elif estrategia == "bm25":
            final = r_bm25[:k]
        else:
            rrf = {}
            for ranking in (r_denso, r_bm25):
                for pos, i in enumerate(ranking, start=1):
                    rrf[i] = rrf.get(i, 0.0) + 1.0 / (k_rrf + pos)
            candidatos = self._dedup(sorted(rrf, key=lambda i: -rrf[i]), pool)
            if estrategia == "hibrida":
                final = candidatos[:k]
            else:
                if self.reranker is None:
                    raise ValueError("estratégia hibrida_rerank exige um reranker (CrossEncoder)")
                t_r = time.time()
                s_rr = self.reranker.predict([(consulta, self.textos[i]) for i in candidatos], show_progress_bar=False)
                info["ms_rerank"] = int((time.time() - t_r) * 1000)
                ordem = np.argsort(-np.asarray(s_rr))
                rerank_por_idx = {candidatos[o]: float(s_rr[o]) for o in ordem}
                final = [candidatos[o] for o in ordem[:k]]

        resultados = []
        for pos, i in enumerate(final, start=1):
            resultados.append({
                "idx": int(i),
                "posicao": pos,
                "similaridade": round(float(self.E[i] @ q_vec), 4),   # cosseno, sempre calculado (threshold)
                "score_bm25": round(bm25_por_idx[i], 4) if i in bm25_por_idx else None,
                "score_rrf": round(rrf.get(i, 0.0), 6) if estrategia in ("hibrida", "hibrida_rerank") else None,
                "score_rerank": round(rerank_por_idx[i], 4) if estrategia == "hibrida_rerank" else None,
            })
        info["ms"] = int((time.time() - t0) * 1000)
        return resultados, info
