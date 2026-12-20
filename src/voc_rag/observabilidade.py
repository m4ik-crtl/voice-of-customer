"""Observabilidade: tracing com LangSmith (opcional) e logs em tabelas Delta.

- `traceable(...)` decora funções do pipeline e do agente. Se o pacote langsmith não estiver instalado ou o
  tracing estiver desligado (LANGSMITH_TRACING != "true"), a função roda normalmente, sem nenhuma chamada de rede.
- `enviar_traces()` força o envio dos traces pendentes (chamado ao fim de cada pergunta).
- `gravar_linha_delta()` acrescenta um registro a uma tabela Delta sem nunca interromper o pipeline.
"""
import os

try:
    from langsmith import traceable as _traceable_langsmith
except ImportError:  # langsmith não instalado: decorador vira identidade
    _traceable_langsmith = None


def traceable(**kwargs):
    def decorador(func):
        if _traceable_langsmith is None:
            return func
        return _traceable_langsmith(**kwargs)(func)
    return decorador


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
