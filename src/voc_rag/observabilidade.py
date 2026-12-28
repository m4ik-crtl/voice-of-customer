"""Observabilidade: tracing (MLflow e LangSmith, ambos opcionais), progresso das etapas e logs em tabelas Delta.

- `traceable(...)` decora as funções do pipeline e do agente. A cada chamada ela:
  1. avisa quem estiver ouvindo o progresso (`ouvir_progresso`), o que o app usa para mostrar cada etapa ao vivo;
  2. registra um span no **MLflow Tracing** se `VOC_MLFLOW_TRACING=true` (traces na aba Traces do experimento);
  3. registra um run no **LangSmith** se o pacote estiver instalado e `LANGSMITH_TRACING=true`.
  Sem nada disso configurado, a função roda normalmente, sem nenhuma chamada de rede.
- `ultimo_trace_id()` / `url_trace()` dão o ID e o link do trace da última pergunta (MLflow).
- `registrar_feedback()` grava a avaliação 👍/👎 do usuário no trace do MLflow.
- `enviar_traces()` força o envio dos traces pendentes do LangSmith (chamado ao fim de cada pergunta).
- `gravar_linha_delta()` acrescenta um registro a uma tabela Delta sem nunca interromper o pipeline.
"""
import functools
import os
import threading
import time

try:
    from langsmith import traceable as _traceable_langsmith
except ImportError:  # langsmith não instalado: decorador vira identidade
    _traceable_langsmith = None

# tipos de etapa do LangSmith -> tipos de span do MLflow (o nó raiz "agente_voc" vira AGENT)
_TIPOS_MLFLOW = {"llm": "LLM", "retriever": "RETRIEVER", "tool": "TOOL", "chain": "CHAIN"}
_local = threading.local()


# ---------------------------------------------------------------- progresso (streaming no app)
class ouvir_progresso:
    """`with ouvir_progresso(callback):` chama callback(evento, nome, segundos) no início e no fim de cada etapa
    decorada, na thread atual. Eventos: "inicio", "fim", "erro"."""

    def __init__(self, callback):
        self.callback = callback

    def __enter__(self):
        _local.ouvintes = getattr(_local, "ouvintes", []) + [self.callback]
        return self

    def __exit__(self, *exc):
        _local.ouvintes = [c for c in getattr(_local, "ouvintes", []) if c is not self.callback]
        return False


def _emitir(evento: str, nome: str, segundos: float = 0.0):
    for cb in getattr(_local, "ouvintes", []):
        try:
            cb(evento, nome, segundos)
        except Exception:   # o progresso nunca derruba o pipeline
            pass


# ---------------------------------------------------------------- MLflow
def mlflow_ativo() -> bool:
    if os.environ.get("VOC_MLFLOW_TRACING", "").lower() != "true":
        return False
    try:
        import mlflow  # noqa: F401
        return True
    except ImportError:
        return False


def _com_mlflow(func, nome: str, run_type: str):
    import mlflow
    tipo = "AGENT" if nome == "agente_voc" else _TIPOS_MLFLOW.get(run_type, "UNKNOWN")
    return mlflow.trace(func, name=nome, span_type=tipo)


def ultimo_trace_id():
    if not mlflow_ativo():
        return None
    try:
        import mlflow
        try:
            return mlflow.get_last_active_trace_id(thread_local=True)
        except TypeError:   # versões sem o argumento
            return mlflow.get_last_active_trace_id()
    except Exception:
        return None


def url_trace(trace_id: str):
    """Link para o trace na interface do MLflow do workspace (<workspace>/ml/experiments/<id>/traces/<trace>)."""
    host = os.environ.get("DATABRICKS_HOST", "").strip().rstrip("/")
    experimento = os.environ.get("MLFLOW_EXPERIMENT_ID", "").strip()
    if not (trace_id and host and experimento):
        return None
    if not host.startswith("http"):
        host = "https://" + host
    return f"{host}/ml/experiments/{experimento}/traces/{trace_id}"


def registrar_feedback(trace_id: str, positivo: bool, usuario: str = "", comentario: str = "") -> bool:
    if not (trace_id and mlflow_ativo()):
        return False
    try:
        import mlflow
        from mlflow.entities import AssessmentSource, AssessmentSourceType
        mlflow.log_feedback(trace_id=trace_id, name="avaliacao_usuario", value=bool(positivo),
                            source=AssessmentSource(source_type=AssessmentSourceType.HUMAN, source_id=usuario or "app"),
                            rationale=comentario or None)
        return True
    except Exception as e:
        print(f"⚠️ Feedback não registrado no MLflow: {type(e).__name__}: {str(e)[:200]}")
        return False


# ---------------------------------------------------------------- decorador
def traceable(run_type: str = "chain", name: str = None, **kwargs):
    def decorador(func):
        nome = name or func.__name__
        base = _traceable_langsmith(run_type=run_type, name=nome, **kwargs)(func) if _traceable_langsmith else func
        cache = {}

        @functools.wraps(func)
        def envoltorio(*args, **kw):
            t0 = time.time()
            _emitir("inicio", nome)
            try:
                if mlflow_ativo():
                    if "mlflow" not in cache:   # MLflow por dentro (lê a assinatura original), LangSmith por fora
                        try:
                            f = _com_mlflow(func, nome, run_type)
                            cache["mlflow"] = (_traceable_langsmith(run_type=run_type, name=nome, **kwargs)(f)
                                               if _traceable_langsmith else f)
                        except Exception:
                            cache["mlflow"] = base
                    resultado = cache["mlflow"](*args, **kw)
                else:
                    resultado = base(*args, **kw)
            except Exception:
                _emitir("erro", nome, time.time() - t0)
                raise
            _emitir("fim", nome, time.time() - t0)
            return resultado
        return envoltorio
    return decorador


# ---------------------------------------------------------------- LangSmith
def langsmith_ativo() -> bool:
    return _traceable_langsmith is not None and os.environ.get("LANGSMITH_TRACING", "").lower() == "true"


def url_projeto_langsmith() -> str:
    projeto = os.environ.get("LANGSMITH_PROJECT", "voice-of-customer-rag")
    return f"https://smith.langchain.com (projeto: {projeto})"


def enviar_traces():
    if not langsmith_ativo():
        return
    try:
        from langsmith.run_trees import get_cached_client
        get_cached_client().flush()
    except Exception:
        pass


# ---------------------------------------------------------------- Delta
def gravar_linha_delta(spark, tabela: str, registro: dict, schema) -> bool:
    if spark is None:
        return False
    try:
        linha = {c.name: registro.get(c.name) for c in schema.fields}
        (spark.createDataFrame([linha], schema=schema)
              .write.format("delta").mode("append").option("mergeSchema", "true")
              .saveAsTable(tabela))
        return True
    except Exception as e:
        print(f"⚠️ Log não gravado em {tabela}: {type(e).__name__}: {str(e)[:200]}")
        if "schema" in str(e).lower() or "column" in str(e).lower():
            print(f"   A tabela existente tem um schema de versão anterior. Para recriá-la: spark.sql('DROP TABLE {tabela}')")
        return False
