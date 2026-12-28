"""Analista VoC como Databricks App (bônus).

O mesmo agente do notebook 07, servido por FastAPI numa página web. O código de negócio é o módulo voc_rag,
copiado para esta pasta pelo notebook 08 na hora de publicar; nada aqui duplica a lógica do RAG.

Diferenças em relação ao notebook, por causa do ambiente do app (2 vCPUs, 6 GB, sem Spark):
- os modelos de embeddings e de re-ranking rodam em ONNX (onnxruntime), sem PyTorch;
- índice FAISS, metadados, KPIs e modelos são lidos do Volume do Unity Catalog pela API de arquivos;
- os logs vão para a saída do app (aba Logs) e, se houver chave, para o LangSmith; não há tabela Delta.
"""
import json
import logging
import os
import sys
import threading
import time
import uuid

import pandas as pd
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

AQUI = os.path.dirname(os.path.abspath(__file__))
for caminho in [AQUI, os.path.join(AQUI, "..", "src")]:   # no app: voc_rag ao lado; localmente: ../src
    if os.path.isdir(os.path.join(caminho, "voc_rag")) and caminho not in sys.path:
        sys.path.insert(0, caminho)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("analista-voc")

VOLUME = os.environ.get("VOC_VOLUME", "/Volumes/workspace/gold/rag_artifacts")
LOCAL = os.environ.get("VOC_ARTEFATOS_LOCAL", "")          # desenvolvimento: lê direto desta pasta
CACHE = os.environ.get("VOC_CACHE", "/tmp/voc_app")
ARQUIVOS = ["reviews_faiss.index", "reviews_metadata.parquet",
            "app/base_gold.parquet", "app/kpis_por_categoria.parquet",
            "app/kpis_status_entrega.parquet", "app/kpis_atraso_vs_nota.parquet"]
PASTAS_MODELOS = ["app/embed_onnx", "app/rerank_onnx"]

SUGESTOES = [
    "Quais são os principais problemas relatados pelos clientes?",
    "Qual categoria tem a pior nota média e o que os clientes reclamam nela?",
    "Quantas avaliações mencionam nota fiscal, troca ou voltagem?",
    "Como a situação da entrega afeta a nota dos clientes?",
    "O que os clientes mais elogiam em cama, mesa e banho?",
]

ESTADO = {"etapa": "iniciando", "erro": None, "modo_llm": None, "pronto": False, "inicio": time.time()}
COMP = {}
SESSOES = {}
TRAVA = threading.Lock()   # 2 vCPUs: uma pergunta por vez evita disputa entre os modelos


# ---------------------------------------------------------------- artefatos
def _baixar_do_volume() -> str:
    """Copia os artefatos do Volume para o disco local do app (API de arquivos, com o service principal do app)."""
    from databricks.sdk import WorkspaceClient
    w = WorkspaceClient()
    os.makedirs(CACHE, exist_ok=True)

    def baixar(rel):
        destino = os.path.join(CACHE, rel)
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        if os.path.exists(destino) and os.path.getsize(destino) > 0:
            return
        resp = w.files.download(f"{VOLUME}/{rel}")
        with open(destino + ".parcial", "wb") as f:
            while True:
                bloco = resp.contents.read(8 * 1024 * 1024)
                if not bloco:
                    break
                f.write(bloco)
        os.replace(destino + ".parcial", destino)
        log.info("baixado %s (%.0f MB)", rel, os.path.getsize(destino) / 1e6)

    for rel in ARQUIVOS:
        ESTADO["etapa"] = f"baixando {rel}"
        baixar(rel)
    for pasta in PASTAS_MODELOS:
        for item in w.files.list_directory_contents(f"{VOLUME}/{pasta}"):
            if not item.is_directory:
                ESTADO["etapa"] = f"baixando {pasta}/{item.name}"
                baixar(f"{pasta}/{item.name}")
    return CACHE


def _chave_gemini() -> str:
    chave = os.environ.get("GEMINI_API_KEY", "").strip()
    if chave:
        return chave
    escopo, nome = os.environ.get("VOC_SECRET_SCOPE", ""), os.environ.get("VOC_SECRET_KEY_GEMINI", "gemini_api_key")
    if escopo:   # alternativa ao valueFrom: o service principal lê o segredo direto (permissão dada pelo notebook 08)
        try:
            import base64
            from databricks.sdk import WorkspaceClient
            valor = WorkspaceClient().secrets.get_secret(scope=escopo, key=nome).value
            return base64.b64decode(valor).decode().strip()
        except Exception as e:  # noqa: BLE001
            log.warning("segredo %s/%s indisponível: %s", escopo, nome, e)
    return ""


def _alcanca(url: str, timeout: float = 6.0) -> bool:
    import urllib.error
    import urllib.request
    try:
        urllib.request.urlopen(url, timeout=timeout)
        return True
    except urllib.error.HTTPError:
        return True          # respondeu (401/404): o domínio é alcançável
    except Exception:        # noqa: BLE001
        return False


def _configurar_langsmith():
    if not os.environ.get("LANGSMITH_API_KEY", "").strip():
        os.environ["LANGSMITH_TRACING"] = "false"
        return "desligado"
    os.environ.setdefault("LANGSMITH_PROJECT", "voice-of-customer-rag")
    os.environ.setdefault("LANGSMITH_ENDPOINT", "https://api.smith.langchain.com")
    ok = _alcanca(os.environ["LANGSMITH_ENDPOINT"] + "/info")
    os.environ["LANGSMITH_TRACING"] = "true" if ok else "false"
    return "ligado" if ok else "sem acesso à internet"


def carregar():
    """Roda em segundo plano: o app já responde (com a tela de carregamento) enquanto os modelos sobem."""
    try:
        from voc_rag.agente import AgenteVoC  # noqa: F401  (falha cedo se faltar dependência)
        from voc_rag.artefatos import MODELOS_PADRAO
        from voc_rag.busca import BuscadorVoC
        from voc_rag.llm import GeminiRotativo
        from voc_rag.onnx_modelos import EmbedderONNX, RerankerONNX
        from voc_rag.pipeline import ConfigPipeline, PipelineVoC
        import faiss

        pasta = LOCAL or _baixar_do_volume()
        ESTADO["etapa"] = "carregando índice e metadados"
        index = faiss.read_index(os.path.join(pasta, "reviews_faiss.index"))
        df_docs = pd.read_parquet(os.path.join(pasta, "reviews_metadata.parquet")).reset_index(drop=True)
        E = index.reconstruct_n(0, index.ntotal).astype("float32")
        base_gold = pd.read_parquet(os.path.join(pasta, "app", "base_gold.parquet"))
        kpis = {k: pd.read_parquet(os.path.join(pasta, "app", f"kpis_{k}.parquet"))
                for k in ["por_categoria", "status_entrega", "atraso_vs_nota"]}
        kpis = {"por_categoria": kpis["por_categoria"], "por_status_entrega": kpis["status_entrega"],
                "atraso_vs_nota": kpis["atraso_vs_nota"]}

        ESTADO["etapa"] = "carregando modelos (ONNX)"
        embed = EmbedderONNX(os.path.join(pasta, "app", "embed_onnx"))
        rerank = RerankerONNX(os.path.join(pasta, "app", "rerank_onnx"))
        buscador = BuscadorVoC(df_docs, E, embed, reranker=rerank)

        ESTADO["etapa"] = "verificando o acesso ao Gemini"
        langsmith = _configurar_langsmith()
        chave, llm = _chave_gemini(), None
        if not chave:
            ESTADO["modo_llm"] = "sem chave do Gemini: respostas extrativas e roteamento por regras"
        elif not _alcanca("https://generativelanguage.googleapis.com/"):
            ESTADO["modo_llm"] = "o app não alcança a API do Gemini: respostas extrativas e roteamento por regras"
        else:
            llm = GeminiRotativo(chave, MODELOS_PADRAO, timeout_s=30, cooldown_s=300, rodadas=2, intervalo_min_s=4.2)
            ESTADO["modo_llm"] = "Gemini com rotação de modelos"
        pipeline = PipelineVoC(df_docs, buscador, llm=llm, config=ConfigPipeline(estrategia_busca="hibrida_rerank"))
        COMP.update(pipeline=pipeline, base_gold=base_gold, kpis=kpis, llm=llm, n=len(df_docs))
        ESTADO.update(etapa="pronto", pronto=True, langsmith=langsmith)
        log.info("pronto em %.0f s | %d avaliações | LLM: %s | LangSmith: %s",
                 time.time() - ESTADO["inicio"], len(df_docs), ESTADO["modo_llm"], langsmith)
    except Exception as e:  # noqa: BLE001
        log.exception("falha ao carregar")
        ESTADO.update(etapa="erro", erro=f"{type(e).__name__}: {e}")


def _agente(sessao: str):
    from voc_rag.agente import AgenteVoC
    if sessao not in SESSOES:
        if len(SESSOES) > 200:   # memória simples: descarta a sessão mais antiga
            SESSOES.pop(next(iter(SESSOES)))
        SESSOES[sessao] = AgenteVoC(COMP["pipeline"], COMP["base_gold"], COMP["kpis"], llm=COMP["llm"])
    return SESSOES[sessao]


# ---------------------------------------------------------------- API
app = FastAPI(title="Analista VoC", docs_url="/api/docs")
threading.Thread(target=carregar, daemon=True).start()


class Pergunta(BaseModel):
    pergunta: str = Field(..., min_length=2, max_length=600)
    sessao: str = Field(default_factory=lambda: uuid.uuid4().hex[:8], max_length=40)


@app.get("/api/estado")
def estado():
    return {k: v for k, v in ESTADO.items() if k != "inicio"} | {"segundos": round(time.time() - ESTADO["inicio"])}


@app.post("/api/perguntar")
def perguntar(p: Pergunta):
    from voc_rag.chat_ui import render_turno
    if not ESTADO["pronto"]:
        return JSONResponse({"erro": f"O app ainda está carregando ({ESTADO['etapa']})."}, status_code=503)
    with TRAVA:
        turno = _agente(p.sessao).perguntar(p.pergunta.strip())
    log.info("turno %s", json.dumps({"sessao": p.sessao, "pergunta": p.pergunta, "status": turno.get("status"),
                                      "ferramentas": [x.get("acao") for x in turno.get("passos", [])],
                                      "latencia_ms": turno.get("latencia_ms")}, ensure_ascii=False))
    return {"html": render_turno(turno), "status": turno.get("status")}


@app.post("/api/nova_conversa")
def nova_conversa(p: dict):
    SESSOES.pop(str(p.get("sessao", "")), None)
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def pagina():
    from voc_rag.chat_ui import CSS
    with open(os.path.join(AQUI, "static", "index.html"), encoding="utf-8") as f:
        modelo = f.read()
    return modelo.replace("{{CSS}}", CSS).replace("{{SUGESTOES}}", json.dumps(SUGESTOES, ensure_ascii=False))
