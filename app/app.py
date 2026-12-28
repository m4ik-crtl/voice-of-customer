"""Analista VoC como Databricks App (bônus).

O mesmo agente do notebook 07, servido por FastAPI numa página web. O código de negócio é o módulo voc_rag,
copiado para esta pasta pelo notebook 08 na hora de publicar; nada aqui duplica a lógica do RAG.

O que o app acrescenta ao notebook:
- **streaming**: cada etapa do agente (decisão, ferramenta, interpretação, busca, geração) aparece na tela na hora;
- **filtros na interface**: categoria, nota, situação da entrega e ano valem para todas as ferramentas do turno;
- **MLflow Tracing**: cada pergunta vira um trace no experimento do app, com usuário e sessão, e a resposta traz o link;
- **feedback 👍/👎**: gravado no trace do MLflow (avaliação humana) e na tabela de logs;
- **logs em Delta**: uma linha por pergunta e por feedback em gold.app_logs, pelo SQL warehouse, em segundo plano.

Diferenças em relação ao notebook, por causa do ambiente do app (2 vCPUs, 6 GB, sem Spark):
- os modelos de embeddings e de re-ranking rodam em ONNX (onnxruntime), sem PyTorch;
- índice FAISS, metadados, KPIs e modelos são lidos do Volume do Unity Catalog pela API de arquivos.
"""
import contextlib
import json
import logging
import os
import queue
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pandas as pd
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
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
TABELA_LOGS = os.environ.get("VOC_TABELA_LOGS", "")       # ex.: workspace.gold.app_logs
WAREHOUSE = os.environ.get("DATABRICKS_WAREHOUSE_ID", "")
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
ROTULOS = {   # etapas decoradas com traceable -> texto mostrado ao vivo na página
    "agente_voc": "Analisando a pergunta",
    "gemini_rotativo": "Consultando o Gemini",
    "buscar_avaliacoes": "Ferramenta: buscar avaliações (RAG)",
    "consultar_indicadores": "Ferramenta: consultar indicadores da camada Gold",
    "contar_mencoes": "Ferramenta: contar menções na base inteira",
    "interpretar_pergunta": "Interpretando a pergunta (filtros e consultas de busca)",
    "recuperar_evidencias": "Busca híbrida (BM25 + vetorial) com re-ranking",
    "gerar_resposta": "Escrevendo a resposta com as evidências",
}
STATUS_ENTREGA = {"no_prazo": "Entregue no prazo", "atrasado": "Entregue com atraso",
                  "nao_entregue": "Não entregue", "cancelado": "Cancelado"}

ESTADO = {"etapa": "iniciando", "erro": None, "modo_llm": None, "pronto": False, "inicio": time.time()}
COMP = {}
SESSOES = {}
TURNOS = {}                # trace_id -> resumo do turno (para o feedback)
TRAVA = threading.Lock()   # 2 vCPUs: uma pergunta por vez evita disputa entre os modelos


# ---------------------------------------------------------------- logs em Delta (em segundo plano)
COLUNAS_LOG = {"timestamp_utc": "TIMESTAMP", "tipo": "STRING", "sessao_id": "STRING", "turno": "INT",
               "usuario": "STRING", "pergunta": "STRING", "filtros": "STRING", "status": "STRING",
               "ferramentas": "STRING", "modelos": "STRING", "tokens": "INT", "latencia_ms": "INT",
               "trace_id": "STRING", "feedback": "INT", "comentario": "STRING", "prompt_version": "STRING"}


class LogDelta:
    """Grava cada evento em TABELA_LOGS pelo SQL warehouse (Statement Execution API). Nunca bloqueia a resposta."""

    def __init__(self):
        self.ativo = bool(TABELA_LOGS and WAREHOUSE)
        self.fila = queue.Queue()
        if self.ativo:
            threading.Thread(target=self._loop, daemon=True).start()

    def registrar(self, **linha):
        if self.ativo:
            linha.setdefault("timestamp_utc", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"))
            self.fila.put(linha)

    def _loop(self):
        from databricks.sdk import WorkspaceClient
        from databricks.sdk.service.sql import StatementParameterListItem
        w = WorkspaceClient()
        cols = list(COLUNAS_LOG)
        sql = f"INSERT INTO {TABELA_LOGS} ({', '.join(cols)}) VALUES ({', '.join(':' + c for c in cols)})"
        while True:
            linha = self.fila.get()
            try:
                params = [StatementParameterListItem(name=c, type=COLUNAS_LOG[c],
                                                     value=None if linha.get(c) is None else str(linha[c])) for c in cols]
                r = w.statement_execution.execute_statement(statement=sql, warehouse_id=WAREHOUSE, parameters=params,
                                                            wait_timeout="50s")
                estado = str(getattr(r.status, "state", ""))
                if not estado.endswith("SUCCEEDED"):
                    log.warning("log Delta não confirmado (%s): %s", estado, getattr(r.status, "error", ""))
            except Exception as e:  # noqa: BLE001
                log.warning("log Delta falhou: %s: %s", type(e).__name__, str(e)[:300])


LOGS = LogDelta()


# ---------------------------------------------------------------- artefatos
def _baixar_do_volume() -> str:
    """Copia os artefatos do Volume para o disco local do app (API de arquivos, com o service principal do app).
    Os arquivos são baixados em paralelo: quase 1 GB, a maior parte nos dois modelos ONNX."""
    from databricks.sdk import WorkspaceClient
    w = WorkspaceClient()
    os.makedirs(CACHE, exist_ok=True)

    def baixar(rel):
        destino = os.path.join(CACHE, rel)
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        if os.path.exists(destino) and os.path.getsize(destino) > 0:
            return 0
        resp = w.files.download(f"{VOLUME}/{rel}")
        with open(destino + ".parcial", "wb") as f:
            while True:
                bloco = resp.contents.read(8 * 1024 * 1024)
                if not bloco:
                    break
                f.write(bloco)
        os.replace(destino + ".parcial", destino)
        return os.path.getsize(destino)

    rels = list(ARQUIVOS)
    for pasta in PASTAS_MODELOS:
        rels += [f"{pasta}/{i.name}" for i in w.files.list_directory_contents(f"{VOLUME}/{pasta}") if not i.is_directory]
    t0, feitos, total = time.time(), 0, 0
    with ThreadPoolExecutor(max_workers=6) as ex:
        for tam in ex.map(baixar, rels):
            feitos += 1
            total += tam
            ESTADO["etapa"] = f"baixando artefatos do Volume ({feitos}/{len(rels)} arquivos, {total / 1e6:.0f} MB)"
    log.info("artefatos: %d arquivos, %.0f MB em %.0f s", len(rels), total / 1e6, time.time() - t0)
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


def _configurar_mlflow():
    from voc_rag.observabilidade import mlflow_ativo
    if not mlflow_ativo():
        return "desligado"
    try:
        import mlflow
        mlflow.set_tracking_uri(os.environ.get("MLFLOW_TRACKING_URI", "databricks"))
        if os.environ.get("MLFLOW_EXPERIMENT_ID"):
            mlflow.set_experiment(experiment_id=os.environ["MLFLOW_EXPERIMENT_ID"])
        return f"ligado (experimento {os.environ.get('MLFLOW_EXPERIMENT_ID', 'padrão')})"
    except Exception as e:  # noqa: BLE001
        os.environ["VOC_MLFLOW_TRACING"] = "false"
        log.warning("MLflow desligado: %s: %s", type(e).__name__, e)
        return "indisponível"


def carregar():
    """Roda em segundo plano: o app já responde (com a tela de carregamento) enquanto os modelos sobem."""
    try:
        from voc_rag.agente import AgenteVoC  # noqa: F401  (falha cedo se faltar dependência)
        from voc_rag.artefatos import MODELOS_PADRAO
        from voc_rag.busca import STATUS_VALIDOS, BuscadorVoC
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
        kpis = {"por_categoria": pd.read_parquet(os.path.join(pasta, "app", "kpis_por_categoria.parquet")),
                "por_status_entrega": pd.read_parquet(os.path.join(pasta, "app", "kpis_status_entrega.parquet")),
                "atraso_vs_nota": pd.read_parquet(os.path.join(pasta, "app", "kpis_atraso_vs_nota.parquet"))}

        ESTADO["etapa"] = "carregando modelos (ONNX)"
        embed = EmbedderONNX(os.path.join(pasta, "app", "embed_onnx"))
        rerank = RerankerONNX(os.path.join(pasta, "app", "rerank_onnx"))
        buscador = BuscadorVoC(df_docs, E, embed, reranker=rerank)

        ESTADO["etapa"] = "configurando observabilidade e o acesso ao Gemini"
        langsmith, mlflow_estado = _configurar_langsmith(), _configurar_mlflow()
        chave, llm = _chave_gemini(), None
        if not chave:
            ESTADO["modo_llm"] = "sem chave do Gemini: respostas extrativas e roteamento por regras"
        elif not _alcanca("https://generativelanguage.googleapis.com/"):
            ESTADO["modo_llm"] = "o app não alcança a API do Gemini: respostas extrativas e roteamento por regras"
        else:
            llm = GeminiRotativo(chave, MODELOS_PADRAO, timeout_s=30, cooldown_s=300, rodadas=2, intervalo_min_s=4.2)
            ESTADO["modo_llm"] = "Gemini com rotação de modelos"
        pipeline = PipelineVoC(df_docs, buscador, llm=llm, config=ConfigPipeline(estrategia_busca="hibrida_rerank"))
        anos = sorted(int(a) for a in getattr(pipeline, "anos_validos", []) if int(a) > 0)
        COMP.update(pipeline=pipeline, base_gold=base_gold, kpis=kpis, llm=llm, n=len(df_docs),
                    opcoes={"categorias": sorted(pipeline.categorias), "anos": anos,
                            "status": [{"valor": s, "rotulo": STATUS_ENTREGA.get(s, s)} for s in STATUS_VALIDOS]})
        ESTADO.update(etapa="pronto", pronto=True, langsmith=langsmith, mlflow=mlflow_estado,
                      logs_delta="ligado" if LOGS.ativo else "desligado")
        log.info("pronto em %.0f s | %d avaliações | LLM: %s | MLflow: %s | LangSmith: %s | logs Delta: %s",
                 time.time() - ESTADO["inicio"], len(df_docs), ESTADO["modo_llm"], mlflow_estado, langsmith,
                 ESTADO["logs_delta"])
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


def _usuario(request: Request) -> str:
    """O proxy dos Databricks Apps informa quem está usando o app."""
    return (request.headers.get("x-forwarded-email") or request.headers.get("x-forwarded-preferred-username")
            or request.headers.get("x-forwarded-user") or "anonimo")


# ---------------------------------------------------------------- uma pergunta (usada pelas duas rotas)
def executar_turno(p, usuario: str, ouvinte=None) -> dict:
    from voc_rag.chat_ui import render_turno
    from voc_rag.observabilidade import mlflow_ativo, ouvir_progresso, ultimo_trace_id, url_trace
    from voc_rag.prompts import PROMPT_VERSION
    agente = _agente(p.sessao)
    guardado = {}

    def rodar(pergunta: str, filtros: dict):
        if mlflow_ativo():
            import mlflow
            try:
                mlflow.update_current_trace(
                    metadata={"mlflow.trace.session": p.sessao, "mlflow.trace.user": usuario},
                    tags={"origem": "databricks_app", "filtros": json.dumps(p.filtros or {}, ensure_ascii=False)})
            except Exception:  # noqa: BLE001
                pass
        turno = agente.perguntar(pergunta, filtros=filtros)
        guardado["turno"] = turno
        return {"status": turno.get("status"), "resposta": turno.get("resposta", "")}

    if mlflow_ativo():
        import mlflow
        rodar = mlflow.trace(rodar, name="analista_voc_app", span_type="AGENT")
    with ouvir_progresso(ouvinte) if ouvinte else contextlib.nullcontext():
        rodar(p.pergunta.strip(), p.filtros or {})
    turno = guardado["turno"]
    trace_id = ultimo_trace_id()
    ferramentas = [x.get("acao") for x in turno.get("passos", [])]
    resumo = {"sessao": p.sessao, "turno": turno.get("turno"), "pergunta": p.pergunta}
    if trace_id:
        TURNOS[trace_id] = resumo
    LOGS.registrar(tipo="pergunta", sessao_id=p.sessao, turno=turno.get("turno"), usuario=usuario,
                   pergunta=p.pergunta, filtros=json.dumps(turno.get("filtros_interface") or {}, ensure_ascii=False),
                   status=turno.get("status"), ferramentas=",".join(ferramentas), modelos=",".join(turno.get("modelos", [])),
                   tokens=int(turno.get("tokens", 0)), latencia_ms=int(turno.get("latencia_ms", 0)), trace_id=trace_id,
                   prompt_version=PROMPT_VERSION)
    log.info("turno %s", json.dumps({"sessao": p.sessao, "usuario": usuario, "pergunta": p.pergunta,
                                      "status": turno.get("status"), "ferramentas": ferramentas,
                                      "latencia_ms": turno.get("latencia_ms"), "trace_id": trace_id}, ensure_ascii=False))
    return {"html": render_turno(turno), "status": turno.get("status"), "trace_id": trace_id,
            "url_trace": url_trace(trace_id) if trace_id else None, "turno": turno.get("turno")}


# ---------------------------------------------------------------- API
app = FastAPI(title="Analista VoC", docs_url="/api/docs")
threading.Thread(target=carregar, daemon=True).start()


class Pergunta(BaseModel):
    pergunta: str = Field(..., min_length=2, max_length=600)
    sessao: str = Field(default_factory=lambda: uuid.uuid4().hex[:8], max_length=40)
    filtros: dict = Field(default_factory=dict)


class Feedback(BaseModel):
    trace_id: str = Field(..., max_length=80)
    positivo: bool
    comentario: str = Field(default="", max_length=500)
    sessao: str = Field(default="", max_length=40)


@app.get("/api/estado")
def estado():
    return {k: v for k, v in ESTADO.items() if k != "inicio"} | {"segundos": round(time.time() - ESTADO["inicio"])}


@app.get("/api/opcoes")
def opcoes():
    return COMP.get("opcoes", {"categorias": [], "anos": [], "status": []})


def _nao_pronto():
    return JSONResponse({"erro": f"O app ainda está carregando ({ESTADO['etapa']})."}, status_code=503)


@app.post("/api/perguntar")
def perguntar(p: Pergunta, request: Request):
    if not ESTADO["pronto"]:
        return _nao_pronto()
    with TRAVA:
        return executar_turno(p, _usuario(request))


@app.post("/api/perguntar_stream")
def perguntar_stream(p: Pergunta, request: Request):
    """Server-Sent Events: uma linha por etapa do agente e, no fim, a resposta completa."""
    if not ESTADO["pronto"]:
        return _nao_pronto()
    usuario, fila = _usuario(request), queue.Queue()

    def ouvinte(evento, nome, segundos):
        if nome in ROTULOS and evento in ("inicio", "fim"):
            fila.put({"tipo": "etapa", "evento": evento, "nome": nome, "rotulo": ROTULOS[nome],
                      "segundos": round(segundos, 1)})

    def trabalhar():
        try:
            if TRAVA.locked():
                fila.put({"tipo": "etapa", "evento": "inicio", "nome": "fila", "rotulo": "Aguardando outra pergunta terminar"})
            with TRAVA:
                fila.put({"tipo": "fim", **executar_turno(p, usuario, ouvinte)})
        except Exception as e:  # noqa: BLE001
            log.exception("erro no turno")
            fila.put({"tipo": "erro", "mensagem": f"{type(e).__name__}: {str(e)[:300]}"})
        finally:
            fila.put(None)

    threading.Thread(target=trabalhar, daemon=True).start()

    def eventos():
        yield ": conectado\n\n"
        while True:
            try:
                item = fila.get(timeout=15)
            except queue.Empty:
                yield ": ping\n\n"          # mantém a conexão aberta durante esperas longas do LLM
                continue
            if item is None:
                break
            yield f"data: {json.dumps(item, ensure_ascii=False, default=str)}\n\n"

    return StreamingResponse(eventos(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/feedback")
def feedback(f: Feedback, request: Request):
    from voc_rag.observabilidade import registrar_feedback
    usuario = _usuario(request)
    no_mlflow = registrar_feedback(f.trace_id, f.positivo, usuario=usuario, comentario=f.comentario)
    turno = TURNOS.get(f.trace_id, {})
    LOGS.registrar(tipo="feedback", sessao_id=f.sessao or turno.get("sessao"), turno=turno.get("turno"), usuario=usuario,
                   pergunta=turno.get("pergunta"), trace_id=f.trace_id, feedback=1 if f.positivo else -1,
                   comentario=f.comentario or None)
    log.info("feedback %s", json.dumps({"trace_id": f.trace_id, "positivo": f.positivo, "usuario": usuario,
                                         "mlflow": no_mlflow}, ensure_ascii=False))
    return {"ok": True, "mlflow": no_mlflow, "delta": LOGS.ativo}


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
