"""Exportação das camadas para CSV dentro do repositório (pasta dados/), para o avaliador ver os dados no GitHub.

No Databricks, a pasta Git do repositório aceita escrita de arquivos pelo notebook; depois basta fazer commit e
push pela interface Git do Databricks. Limites respeitados: tabelas grandes da Bronze vão só como amostra (o GitHub
bloqueia arquivos acima de 100 MB) e as tabelas grandes ganham também uma amostra pequena, que o GitHub mostra como
tabela no navegador.
"""
import json
import os

from .config import achar_raiz


def exportar_csv(df, caminho_relativo: str, amostra: int = None, amostra_extra: int = None) -> str:
    """Grava `df` (Spark ou pandas) em dados/<caminho_relativo>.

    amostra:        grava só as primeiras N linhas (ordem determinística definida por quem chama).
    amostra_extra:  além do arquivo completo, grava <nome>_amostra.csv com N linhas.
    """
    destino = os.path.join(achar_raiz(), "dados", caminho_relativo)
    try:
        return _gravar(df, destino, amostra, amostra_extra)
    except OSError as e:   # ex.: pasta somente leitura; a exportação é um extra, não pode derrubar o notebook
        print(f"⚠️ Não foi possível gravar {destino}: {type(e).__name__}: {e}. "
              "Confira se o notebook está sendo executado a partir da pasta Git do repositório.")
        return None


def _gravar(df, destino, amostra, amostra_extra):
    os.makedirs(os.path.dirname(destino), exist_ok=True)
    if hasattr(df, "toPandas"):
        pdf = (df.limit(amostra) if amostra else df).toPandas()
    else:
        pdf = df.head(amostra) if amostra else df
    pdf = pdf.copy()
    for col in pdf.columns:   # listas/arrays (ex.: review_ids) viram JSON legível, não a representação do numpy
        if pdf[col].map(lambda v: hasattr(v, "__len__") and not isinstance(v, (str, bytes))).any():
            pdf[col] = pdf[col].map(lambda v: json.dumps(list(v), ensure_ascii=False)
                                    if hasattr(v, "__len__") and not isinstance(v, (str, bytes)) else v)
    pdf.to_csv(destino, index=False, encoding="utf-8")
    msg = f"✅ {os.path.relpath(destino, achar_raiz())}: {len(pdf):,} linhas, {os.path.getsize(destino) / 1e6:.1f} MB"
    if amostra_extra:
        base, ext = os.path.splitext(destino)
        pdf.head(amostra_extra).to_csv(f"{base}_amostra{ext}", index=False, encoding="utf-8")
        msg += f" (+ amostra de {min(amostra_extra, len(pdf))} linhas)"
    print(msg)
    return destino
