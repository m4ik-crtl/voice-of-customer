"""Versões leves (ONNX) dos dois modelos do pipeline, para rodar fora do notebook (Databricks App).

Por quê: o app do Free Edition tem 2 vCPUs e 6 GB de RAM e acesso restrito à internet. O sentence-transformers
puxa o PyTorch (vários GB) e baixa os modelos do Hugging Face na primeira execução. Aqui:

- `exportar_modelos_onnx(pasta)` roda NO NOTEBOOK (onde o PyTorch já está instalado): converte o modelo de
  embeddings e o cross-encoder para ONNX e salva junto com os tokenizadores numa pasta do Volume;
- `EmbedderONNX` e `RerankerONNX` rodam NO APP só com onnxruntime + tokenizers (dezenas de MB) e têm a mesma
  interface usada por `busca.BuscadorVoC` (`encode` e `predict`), então o resto do código não muda.
"""
import json
import os

import numpy as np

from .artefatos import EMBED_MODEL_NAME, RERANKER_PADRAO

PASTA_EMBED, PASTA_RERANK = "embed_onnx", "rerank_onnx"
MAX_LEN_EMBED, MAX_LEN_RERANK = 128, 512


# ---------------------------------------------------------------- exportação (notebook)
def exportar_modelos_onnx(pasta_destino: str, verificar: bool = True) -> dict:
    """Converte os dois modelos para ONNX em `pasta_destino` (ex.: o Volume) e confere se as saídas batem."""
    import shutil
    import tempfile

    import torch
    from transformers import AutoModel, AutoModelForSequenceClassification, AutoTokenizer

    tmp = tempfile.mkdtemp(prefix="voc_onnx_")   # gera em disco local e copia: o Volume não aceita escrita parcial
    saida = {}
    for nome, repo, classe, max_len in [(PASTA_EMBED, EMBED_MODEL_NAME, AutoModel, MAX_LEN_EMBED),
                                        (PASTA_RERANK, RERANKER_PADRAO, AutoModelForSequenceClassification, MAX_LEN_RERANK)]:
        local = os.path.join(tmp, nome)
        os.makedirs(local, exist_ok=True)
        tok = AutoTokenizer.from_pretrained(repo)
        modelo = classe.from_pretrained(repo).eval()
        tok.save_pretrained(local)           # gera tokenizer.json (tokenizador "fast"), lido pela lib tokenizers
        exemplo = tok(["texto de exemplo", "outro exemplo um pouco maior"], padding=True, return_tensors="pt")
        nome_saida = "last_hidden_state" if nome == PASTA_EMBED else "logits"
        class _Embrulho(torch.nn.Module):   # passa os argumentos pelo nome (a ordem muda entre versões do transformers)
            def __init__(self, m, campo):
                super().__init__()
                self.m, self.campo = m, campo

            def forward(self, input_ids, attention_mask):
                return getattr(self.m(input_ids=input_ids, attention_mask=attention_mask), self.campo)

        torch.onnx.export(
            _Embrulho(modelo, nome_saida).eval(), (exemplo["input_ids"], exemplo["attention_mask"]),
            os.path.join(local, "model.onnx"),
            input_names=["input_ids", "attention_mask"], output_names=[nome_saida],
            dynamic_axes={"input_ids": {0: "lote", 1: "tokens"}, "attention_mask": {0: "lote", 1: "tokens"},
                          nome_saida: {0: "lote"}},
            opset_version=17, dynamo=False)
        with open(os.path.join(local, "voc_onnx.json"), "w", encoding="utf-8") as f:
            json.dump({"modelo_origem": repo, "max_len": max_len, "saida": nome_saida}, f)
        destino = os.path.join(pasta_destino, nome)
        os.makedirs(destino, exist_ok=True)
        for arq in os.listdir(local):
            shutil.copy2(os.path.join(local, arq), os.path.join(destino, arq))
        tam = sum(os.path.getsize(os.path.join(destino, a)) for a in os.listdir(destino)) / 1e6
        saida[nome] = round(tam, 1)
        print(f"✅ {repo} → {destino} ({tam:.0f} MB)")
    if verificar:
        saida.update(verificar_equivalencia(pasta_destino))
    shutil.rmtree(tmp, ignore_errors=True)
    return saida


def verificar_equivalencia(pasta: str) -> dict:
    """Compara as saídas ONNX com as do sentence-transformers em frases da própria base."""
    from sentence_transformers import CrossEncoder, SentenceTransformer
    frases = ["Produto chegou antes do prazo, recomendo!", "não veio a nota fiscal e o vendedor não responde",
              "A voltagem estava errada, tive que devolver", "ótimo"]
    pares = [("produto chegou atrasado", f) for f in frases]
    st = SentenceTransformer(EMBED_MODEL_NAME).encode(frases, normalize_embeddings=True)
    ox = EmbedderONNX(os.path.join(pasta, PASTA_EMBED)).encode(frases, normalize_embeddings=True)
    cos_min = float(np.min(np.sum(st * ox, axis=1)))
    ce = np.asarray(CrossEncoder(RERANKER_PADRAO).predict(pares, show_progress_bar=False), dtype="float32")
    ro = RerankerONNX(os.path.join(pasta, PASTA_RERANK)).predict(pares)
    dif = float(np.max(np.abs(ce - ro)))
    ok = cos_min > 0.9999 and dif < 1e-3
    print(f"{'✅' if ok else '⚠️'} Equivalência ONNX × sentence-transformers: cosseno mínimo {cos_min:.6f} · "
          f"diferença máxima no re-ranking {dif:.5f}")
    if not ok:
        raise ValueError("As saídas ONNX divergem dos modelos originais: não publique o app com estes arquivos.")
    return {"cosseno_minimo": cos_min, "dif_rerank": dif}


# ---------------------------------------------------------------- inferência (app)
def _preparar_tokenizador(tok, max_len: int):
    """Liga truncagem e padding nas duas APIs da biblioteca tokenizers.

    Até a 0.x: tok.enable_truncation / tok.enable_padding e o próprio objeto codifica.
    A partir da 1.0: as opções viram as propriedades `truncation` e `padding`, e quem codifica é tok.compile().
    """
    if hasattr(tok, "enable_truncation"):
        tok.enable_truncation(max_length=max_len)
        pad_id = tok.token_to_id("<pad>")
        tok.enable_padding(pad_id=pad_id if pad_id is not None else 1, pad_token="<pad>")
        return tok
    from tokenizers import Padding, Truncation
    pad_id = tok.compile().token_to_id("<pad>")
    tok.truncation = Truncation(max_length=max_len)
    tok.padding = Padding(pad_id=pad_id if pad_id is not None else 1, pad_token="<pad>")
    return tok.compile()


class _BaseONNX:
    def __init__(self, pasta: str):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        with open(os.path.join(pasta, "voc_onnx.json"), encoding="utf-8") as f:
            self.meta = json.load(f)
        self.tok = _preparar_tokenizador(Tokenizer.from_file(os.path.join(pasta, "tokenizer.json")), self.meta["max_len"])
        opcoes = ort.SessionOptions()
        opcoes.intra_op_num_threads = max(1, (os.cpu_count() or 2))
        self.sessao = ort.InferenceSession(os.path.join(pasta, "model.onnx"), opcoes, providers=["CPUExecutionProvider"])

    def _rodar(self, codificados):
        ids = np.array([c.ids for c in codificados], dtype="int64")
        mask = np.array([c.attention_mask for c in codificados], dtype="int64")
        return self.sessao.run(None, {"input_ids": ids, "attention_mask": mask})[0], mask


class EmbedderONNX(_BaseONNX):
    """Mesma interface de SentenceTransformer.encode (pooling pela média, como o modelo original)."""

    def encode(self, textos, normalize_embeddings=True, convert_to_numpy=True, batch_size=64, show_progress_bar=False, **_):
        textos = [textos] if isinstance(textos, str) else list(textos)
        saida = []
        for i in range(0, len(textos), batch_size):
            h, mask = self._rodar(self.tok.encode_batch(textos[i:i + batch_size]))
            m = mask[..., None].astype("float32")
            v = (h * m).sum(axis=1) / np.clip(m.sum(axis=1), 1e-9, None)
            if normalize_embeddings:
                v = v / np.clip(np.linalg.norm(v, axis=1, keepdims=True), 1e-12, None)
            saida.append(v.astype("float32"))
        return np.vstack(saida) if saida else np.zeros((0, 384), dtype="float32")


class RerankerONNX(_BaseONNX):
    """Mesma interface de CrossEncoder.predict (devolve o logit, como o CrossEncoder com um rótulo)."""

    def predict(self, pares, batch_size=32, show_progress_bar=False, **_):
        pares = list(pares)
        saida = []
        for i in range(0, len(pares), batch_size):
            lote = pares[i:i + batch_size]
            logits, _ = self._rodar(self.tok.encode_batch([(a, b) for a, b in lote]))
            saida.append(logits[:, 0].astype("float32"))
        return np.concatenate(saida) if saida else np.zeros(0, dtype="float32")


# ---------------------------------------------------------------- experimento: quantização int8
def comparar_int8(pasta_modelos: str, df_docs, E, golden: list, julgamentos, destino_int8: str = "/tmp/voc_int8") -> dict:
    """Quantiza os dois modelos para int8 e compara com fp32 nas consultas do golden set (busca híbrida + re-ranking).

    `julgamentos`: DataFrame com id, review_id e nota (0/1/2) do notebook 06; pares não julgados contam como 0.
    Medido neste projeto: int8 nos dois modelos perde ~0,05 de nDCG@10 e uma pergunta legítima cairia na trava de
    evidência; só o embedding em int8 perde ~0,03. Por isso o app usa os modelos em fp32.
    """
    import shutil
    import time

    from onnxruntime.quantization import QuantType, quantize_dynamic

    from .busca import BuscadorVoC
    for p in [PASTA_EMBED, PASTA_RERANK]:
        d = os.path.join(destino_int8, p)
        os.makedirs(d, exist_ok=True)
        for a in os.listdir(os.path.join(pasta_modelos, p)):
            if a != "model.onnx":
                shutil.copy2(os.path.join(pasta_modelos, p, a), d)
        quantize_dynamic(os.path.join(pasta_modelos, p, "model.onnx"), os.path.join(d, "model.onnx"),
                         weight_type=QuantType.QInt8)
    notas = {(r.id, r.review_id): int(r.nota) for r in julgamentos.itertuples()}

    def ndcg(ids, qid, k=10):
        rel = [notas.get((qid, r), 0) for r in ids[:k]]
        ideal = sorted([v for (q, _), v in notas.items() if q == qid], reverse=True)[:k]
        dcg = sum((2 ** x - 1) / np.log2(i + 2) for i, x in enumerate(rel))
        idcg = sum((2 ** x - 1) / np.log2(i + 2) for i, x in enumerate(ideal))
        return dcg / idcg if idcg else 0.0

    configs = {"fp32": (pasta_modelos, pasta_modelos), "int8_embedding": (destino_int8, pasta_modelos),
               "int8_ambos": (destino_int8, destino_int8)}
    res, base = {}, None
    for nome, (p_emb, p_rr) in configs.items():
        b = BuscadorVoC(df_docs, E, EmbedderONNX(os.path.join(p_emb, PASTA_EMBED)),
                        reranker=RerankerONNX(os.path.join(p_rr, PASTA_RERANK)))
        t0, ranks = time.time(), {}
        for q in golden:
            out, _ = b.buscar(q["consulta"], q["filtros"], k=10, estrategia="hibrida_rerank", pool=30)
            ranks[q["id"]] = ([df_docs.at[x["idx"], "review_id"] for x in out], [x["score_rerank"] for x in out])
        base = base or ranks
        res[nome] = {"ndcg@10": round(float(np.mean([ndcg(v[0], q) for q, v in ranks.items()])), 3),
                     "sobreposicao_top10": round(float(np.mean([len(set(v[0]) & set(base[q][0])) / 10
                                                                for q, v in ranks.items()])), 3),
                     "pior_melhor_evidencia": round(float(min(max(v[1]) for v in ranks.values())), 2),
                     "latencia_ms": round((time.time() - t0) / len(golden) * 1000)}
    return res
