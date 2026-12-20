"""Gráficos do projeto, gerados pelos próprios notebooks e gravados em docs/img/ (usados no README e na apresentação).

Cada função recebe um DataFrame pandas já calculado pelo notebook, desenha o gráfico, mostra na saída da célula e
grava o PNG em docs/img/<nome>.png na raiz do repositório. No Databricks, a pasta Git aceita a escrita de arquivos
pelo notebook (como os CSVs de dados/); depois é só fazer commit e push pela interface Git.

Estilo único para todos os gráficos:
- tema claro, fundo branco, grade discreta, títulos à esquerda;
- verde-azulado (#0a8f84) como cor principal e coral (#e36414) para destacar (estratégia adotada no pipeline,
  detratores) — par validado para daltonismo; cinza para o neutro;
- números no padrão brasileiro (vírgula decimal, ponto de milhar) e rótulos diretos nas barras.
"""
import io
import os

import numpy as np

from .config import achar_raiz

VERDE = "#0a8f84"
CORAL = "#e36414"
CINZA = "#9aa3af"
TEXTO = "#1f2937"
TEXTO2 = "#5b6475"
GRADE = "#e5e7eb"

NOMES_ESTRATEGIA = {
    "vetorial": "Vetorial",
    "bm25": "BM25",
    "hibrida": "Híbrida (RRF)",
    "hibrida_rerank": "Híbrida + re-ranking",
}
ESTRATEGIA_ADOTADA = "hibrida_rerank"
NOMES_STATUS = {
    "no_prazo": "Entregue no prazo",
    "atrasado": "Entregue com atraso",
    "nao_entregue": "Não entregue",
    "cancelado": "Cancelado",
}


# ---------------------------------------------------------------- utilitários
def br(v, casas: int = 2) -> str:
    """Número no padrão brasileiro: 1.234,56."""
    return f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _plt():
    import matplotlib
    import matplotlib.pyplot as plt
    matplotlib.rcParams.update({
        "font.family": "DejaVu Sans", "font.size": 11,
        "axes.edgecolor": GRADE, "axes.labelcolor": TEXTO2, "text.color": TEXTO,
        "xtick.color": TEXTO2, "ytick.color": TEXTO, "figure.facecolor": "white", "axes.facecolor": "white",
    })
    return plt


def _eixo_limpo(ax, grade="x"):
    if grade:
        getattr(ax, f"{grade}axis").grid(True, color=GRADE, lw=0.8)
    ax.set_axisbelow(True)
    for lado in ["top", "right", "left"]:
        ax.spines[lado].set_visible(False)
    ax.tick_params(axis="y", length=0)


def _titulo(fig, titulo, subtitulo=None):
    fig.text(0.015, 0.975, titulo, fontsize=13.5, fontweight="bold", color=TEXTO, va="top")
    if subtitulo:
        fig.text(0.015, 0.975 - 0.065 * (4.0 / fig.get_figheight()), subtitulo, fontsize=10.5, color=TEXTO2, va="top")


def pasta_img() -> str:
    return os.path.join(achar_raiz(), "docs", "img")


def salvar(fig, nome: str, mostrar: bool = True) -> str:
    """Grava docs/img/<nome>.png e mostra a figura na saída da célula."""
    plt = _plt()
    destino = os.path.join(pasta_img(), f"{nome}.png")
    buf = io.BytesIO()   # renderiza em memória e grava de uma vez (a pasta do workspace não aceita seek)
    fig.savefig(buf, format="png", dpi=160, facecolor="white")
    try:
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        with open(destino, "wb") as f:
            f.write(buf.getvalue())
        print(f"🖼️ docs/img/{nome}.png ({len(buf.getvalue()) / 1e3:.0f} KB)")
    except OSError as e:   # gráfico é um extra: não derruba o notebook
        print(f"⚠️ Não foi possível gravar {destino}: {type(e).__name__}: {e}")
        destino = None
    if mostrar:
        plt.show()
    plt.close(fig)
    return destino


# ---------------------------------------------------------------- notebook 03 (Gold)
def distribuicao_notas(pdf, nome="distribuicao_notas"):
    """pdf: colunas review_score, qtd_reviews (uma linha por nota de 1 a 5)."""
    plt = _plt()
    d = pdf.set_index("review_score")["qtd_reviews"].reindex([1, 2, 3, 4, 5], fill_value=0)
    total = d.sum()
    cores = [CORAL, CORAL, CINZA, VERDE, VERDE]
    fig, ax = plt.subplots(figsize=(9, 4.2))
    barras = ax.bar([str(n) for n in d.index], d.values, 0.62, color=cores)
    for b, v in zip(barras, d.values):
        ax.text(b.get_x() + b.get_width() / 2, v + total * 0.008, f"{br(100 * v / total, 1)}%\n{br(v, 0)}",
                ha="center", va="bottom", fontsize=10, color=TEXTO)
    ax.set_xticks(range(5))
    ax.set_xticklabels(["1\ndetrator", "2\ndetrator", "3\nneutro", "4\npromotor", "5\npromotor"])
    ax.set_ylim(0, d.max() * 1.22)
    ax.set_yticks([])
    _eixo_limpo(ax, grade=None)
    ax.spines["left"].set_visible(False)
    det = 100 * d.loc[[1, 2]].sum() / total
    _titulo(fig, "Distribuição das notas das avaliações com comentário",
            f"{br(total, 0)} avaliações · {br(det, 1)}% são detratores (notas 1 e 2)")
    fig.tight_layout(rect=(0, 0, 1, 0.84))
    return salvar(fig, nome)


def nota_por_status_entrega(pdf, nome="nota_por_status_entrega"):
    """pdf: gold.kpis_status_entrega (status_entrega, qtd_reviews, nota_media, pct_detratores)."""
    plt = _plt()
    ordem = [s for s in NOMES_STATUS if s in set(pdf["status_entrega"])]
    k = pdf.set_index("status_entrega").loc[ordem]
    fig, ax = plt.subplots(figsize=(9, 4.0))
    y = np.arange(len(k))[::-1]
    barras = ax.barh(y, k["nota_media"], 0.55, color=VERDE)
    for b, (_, r) in zip(barras, k.iterrows()):
        ax.text(r["nota_media"] + 0.05, b.get_y() + b.get_height() / 2,
                f"{br(r['nota_media'])}   ·   {r['pct_detratores']:.0f}% detratores   ·   {br(r['qtd_reviews'], 0)} avaliações",
                va="center", fontsize=10, color=TEXTO)
    ax.set_yticks(y)
    ax.set_yticklabels([NOMES_STATUS[s] for s in k.index], fontsize=11)
    ax.set_xlim(0, 7.4)
    ax.set_xticks([0, 1, 2, 3, 4, 5])
    ax.set_xlabel("Nota média da avaliação (1 a 5)")
    _eixo_limpo(ax)
    _titulo(fig, "A situação da entrega derruba a nota",
            f"{br(k['qtd_reviews'].sum(), 0)} avaliações com comentário · detratores = notas 1 e 2")
    fig.tight_layout(rect=(0, 0, 1, 0.86))
    return salvar(fig, nome)


def categorias_criticas(pdf, pct_geral: float, min_reviews: int = 300, top: int = 10, nome="categorias_criticas"):
    """pdf: gold.kpis_por_categoria. Mostra as `top` categorias com mais detratores entre as que têm volume."""
    plt = _plt()
    k = (pdf[pdf["qtd_reviews"] >= min_reviews].sort_values("pct_detratores", ascending=False).head(top))
    fig, ax = plt.subplots(figsize=(9, 0.42 * len(k) + 1.9))
    y = np.arange(len(k))[::-1]
    barras = ax.barh(y, k["pct_detratores"], 0.6, color=VERDE)
    for b, (_, r) in zip(barras, k.iterrows()):
        ax.text(r["pct_detratores"] + 0.4, b.get_y() + b.get_height() / 2,
                f"{br(r['pct_detratores'], 1)}%  ·  nota {br(r['nota_media'])}  ·  {br(r['qtd_reviews'], 0)} aval.",
                va="center", fontsize=9.5, color=TEXTO, zorder=4,
                bbox=dict(facecolor="white", edgecolor="none", pad=1.5))
    ax.axvline(pct_geral, color=CORAL, lw=1.5, ls="--", zorder=2)
    ax.text(pct_geral, len(k) - 0.35, f" média geral {br(pct_geral, 1)}%", color=CORAL, fontsize=9.5, va="bottom")
    ax.set_yticks(y)
    ax.set_yticklabels([str(c).replace("_", " ") for c in k["categoria_principal"]], fontsize=10.5)
    ax.set_xlim(0, k["pct_detratores"].max() * 1.75)
    ax.set_xlabel("% de detratores (notas 1 e 2)")
    _eixo_limpo(ax)
    _titulo(fig, "Categorias com mais clientes insatisfeitos",
            f"Categorias com pelo menos {br(min_reviews, 0)} avaliações com comentário")
    fig.tight_layout(rect=(0, 0, 1, 1 - 0.85 / fig.get_figheight()))
    return salvar(fig, nome)


# ---------------------------------------------------------------- notebook 05 (pipeline e observabilidade)
def latencia_por_etapa(logs, nome="latencia_por_etapa"):
    """logs: linhas de gold.rag_observability_logs (uma por pergunta)."""
    plt = _plt()
    etapas = [("latencia_interpretacao_ms", "Interpretação da pergunta\n(LLM: self-query)"),
              ("latencia_retrieval_ms", "Recuperação\n(híbrida + re-ranking)"),
              ("latencia_geracao_ms", "Geração da resposta\n(LLM)"),
              ("latencia_total_ms", "Total")]
    # perguntas recusadas pelos guardrails não passam por todas as etapas: a etapa ausente é ignorada
    vals = [logs[c].astype(float).dropna() for c, _ in etapas]
    med = [v.median() / 1000 if len(v) else 0.0 for v in vals]
    p95 = [np.percentile(v, 95) / 1000 if len(v) else 0.0 for v in vals]
    fig, ax = plt.subplots(figsize=(9, 4.2))
    y = np.arange(len(etapas))[::-1]
    barras = ax.barh(y, med, 0.55, color=[VERDE, VERDE, VERDE, CORAL])
    for b, m, p in zip(barras, med, p95):
        ax.text(m + max(med) * 0.015, b.get_y() + b.get_height() / 2, f"mediana {br(m, 1)} s  ·  p95 {br(p, 1)} s",
                va="center", fontsize=10, color=TEXTO)
    ax.set_yticks(y)
    ax.set_yticklabels([r for _, r in etapas], fontsize=10.5)
    ax.set_xlim(0, max(med) * 1.6)
    ax.set_xlabel("Segundos (mediana por pergunta)")
    _eixo_limpo(ax)
    tok_e, tok_s = int(logs["tokens_entrada"].sum()), int(logs["tokens_saida"].sum())
    sub = f"{len(logs)} perguntas · {br(tok_e, 0)} tokens de entrada, {br(tok_s, 0)} de saída"
    falhas = _falhas_llm(logs)
    if falhas:
        sub += f" · {falhas} falhas do Gemini contornadas pela rotação"
    _titulo(fig, "Onde o tempo de resposta é gasto", sub)
    fig.tight_layout(rect=(0, 0, 1, 0.84))
    return salvar(fig, nome)


def _falhas_llm(logs) -> int:
    """Conta tentativas que falharam (erro_429, erro_503, erro_504...) no histórico da rotação de modelos."""
    import json
    if "historico_modelos" not in logs.columns:
        return 0
    n = 0
    for h in logs["historico_modelos"].dropna():
        try:
            itens = json.loads(h) if isinstance(h, str) else list(h)
        except (ValueError, TypeError):
            continue
        n += sum(1 for e in itens if isinstance(e, dict) and str(e.get("status", "")).startswith("erro"))
    return n


# ---------------------------------------------------------------- notebook 06 (avaliação)
def _ic(texto):
    """'[0.603; 0.774]' -> (0.603, 0.774)."""
    a, b = str(texto).strip("[] ").split(";")
    return float(a), float(b)


def ndcg_estrategias(df_resultado, n_consultas: int, nome="ndcg_estrategias"):
    """df_resultado: tabela da seção 6 do notebook 06 (uma linha por estratégia, com 'ndcg@10 IC95%')."""
    plt = _plt()
    d = df_resultado.set_index("estrategia").loc[[e for e in NOMES_ESTRATEGIA if e in set(df_resultado["estrategia"])]]
    fig, ax = plt.subplots(figsize=(9, 4.2))
    y = np.arange(len(d))[::-1]
    cores = [CORAL if e == ESTRATEGIA_ADOTADA else VERDE for e in d.index]
    ax.barh(y, d["ndcg@10"], 0.55, color=cores)
    for yi, (e, r) in zip(y, d.iterrows()):
        lo, hi = _ic(r["ndcg@10 IC95%"])
        ax.plot([lo, hi], [yi, yi], color=TEXTO2, lw=1.4)
        ax.plot([lo, lo], [yi - 0.12, yi + 0.12], color=TEXTO2, lw=1.4)
        ax.plot([hi, hi], [yi - 0.12, yi + 0.12], color=TEXTO2, lw=1.4)
        ax.text(hi + 0.012, yi, f"{br(r['ndcg@10'])}   (P@5 {br(r['precision@5'])} · MRR {br(r['mrr@10'])})",
                va="center", fontsize=10, color=TEXTO)
    ax.set_yticks(y)
    ax.set_yticklabels([NOMES_ESTRATEGIA[e] + ("  ★" if e == ESTRATEGIA_ADOTADA else "") for e in d.index], fontsize=11)
    ax.set_xlim(0, 1.45)
    ax.set_xticks([0, 0.2, 0.4, 0.6, 0.8, 1.0])
    ax.set_xticklabels([br(v, 1) for v in [0, 0.2, 0.4, 0.6, 0.8, 1.0]])
    ax.set_xlabel("nDCG@10 (maior é melhor) · traço = intervalo de confiança de 95% (bootstrap)")
    _eixo_limpo(ax)
    _titulo(fig, "Qualidade da recuperação por estratégia",
            f"{n_consultas} consultas de referência · relevância julgada por LLM · ★ = estratégia usada no pipeline")
    fig.tight_layout(rect=(0, 0, 1, 0.84))
    return salvar(fig, nome)


def qualidade_vs_latencia(df_resultado, nome="qualidade_vs_latencia"):
    """Troca entre qualidade (nDCG@10) e custo (latência média por consulta)."""
    plt = _plt()
    d = df_resultado.set_index("estrategia")
    fig, ax = plt.subplots(figsize=(9, 4.4))
    for e, r in d.iterrows():
        cor = CORAL if e == ESTRATEGIA_ADOTADA else VERDE
        x, y = r["latência média (ms)"], r["ndcg@10"]
        ax.scatter([x], [y], s=140, color=cor, edgecolor="white", linewidth=2, zorder=3)
        ax.annotate(f"{NOMES_ESTRATEGIA.get(e, e)}\n{br(y)} · {br(x, 0)} ms", (x, y), xytext=(10, -4),
                    textcoords="offset points", fontsize=10, color=TEXTO, va="center")
    ax.set_xscale("log")
    xs = d["latência média (ms)"].astype(float)
    ax.set_xlim(xs.min() / 1.8, xs.max() * 4)
    ys = d["ndcg@10"].astype(float)
    ax.set_ylim(max(0, ys.min() - 0.08), min(1.02, ys.max() + 0.08))
    ticks = [t for t in [10, 30, 100, 300, 1000, 3000, 10000] if ax.get_xlim()[0] <= t <= ax.get_xlim()[1]]
    ax.set_xticks(ticks)
    ax.set_xticklabels([br(t, 0) for t in ticks])
    ax.minorticks_off()
    ax.yaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: br(v)))
    ax.set_xlabel("Latência média por consulta (ms, escala logarítmica)")
    ax.set_ylabel("nDCG@10")
    for lado in ["top", "right"]:
        ax.spines[lado].set_visible(False)
    ax.grid(True, color=GRADE, lw=0.8)
    ax.set_axisbelow(True)
    if ESTRATEGIA_ADOTADA in d.index and "hibrida" in d.index:
        extra = (float(d.at[ESTRATEGIA_ADOTADA, "latência média (ms)"]) - float(d.at["hibrida", "latência média (ms)"])) / 1000
        sub = f"O re-ranking acrescenta cerca de {br(extra, 1)} s por consulta — pouco perto do tempo das chamadas ao LLM"
    else:
        sub = "Latência média de cada estratégia nas consultas de referência"
    _titulo(fig, "Qualidade × tempo de busca", sub)
    fig.tight_layout(rect=(0, 0, 1, 0.84))
    return salvar(fig, nome)


def ndcg_por_tema(df_m, base="vetorial", adotada=ESTRATEGIA_ADOTADA, nome="ndcg_por_tema"):
    """df_m: métricas por consulta (id, estrategia, tema, ndcg@10). Compara a busca vetorial com a adotada."""
    plt = _plt()
    p = df_m.pivot_table(index="tema", columns="estrategia", values="ndcg@10", aggfunc="mean")
    n = df_m[df_m.estrategia == base].groupby("tema")["id"].nunique()
    p = p.loc[p[adotada].sort_values().index]
    fig, ax = plt.subplots(figsize=(9, 0.55 * len(p) + 2.2))
    y = np.arange(len(p))
    h = 0.36
    b1 = ax.barh(y + h / 2 + 0.01, p[base], h, color=VERDE, label=f"{NOMES_ESTRATEGIA[base]} (ponto de partida)")
    b2 = ax.barh(y - h / 2 - 0.01, p[adotada], h, color=CORAL, label=f"{NOMES_ESTRATEGIA[adotada]} (adotada)")
    for barras, col in [(b1, base), (b2, adotada)]:
        for b, v in zip(barras, p[col]):
            ax.text(v + 0.01, b.get_y() + b.get_height() / 2, br(v), va="center", fontsize=9, color=TEXTO)
    ax.set_yticks(y)
    ax.set_yticklabels([f"{t} ({n.get(t, 0)})" for t in p.index], fontsize=10.5)
    ax.set_xlim(0, 1.1)
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: br(v, 1)))
    ax.set_xlabel("nDCG@10 médio do tema (entre parênteses: nº de consultas)")
    _eixo_limpo(ax)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, frameon=False, fontsize=9.5)
    _titulo(fig, "Onde a busca híbrida com re-ranking mais ajuda", "nDCG@10 por tema do conjunto de referência")
    fig.tight_layout(rect=(0, 0, 1, 1 - 1.0 / fig.get_figheight()))
    return salvar(fig, nome)


def calibracao_rerank(df_sim, min_score_rerank: float, min_score_rerank_top: float, nome="calibracao_rerank"):
    """df_sim: pares julgados com colunas nota (0/1/2) e score_rerank. Mostra por que os limiares foram escolhidos.

    Os grupos têm tamanhos diferentes, então cada histograma mostra a % dos pares do próprio grupo.
    """
    plt = _plt()
    rel = df_sim.loc[df_sim.nota == 2, "score_rerank"].astype(float).to_numpy()
    irr = df_sim.loc[df_sim.nota == 0, "score_rerank"].astype(float).to_numpy()
    todos = np.concatenate([rel, irr])
    bins = np.arange(np.floor(todos.min()), np.ceil(todos.max()) + 1, 1.0)
    fig, ax = plt.subplots(figsize=(9, 4.6))
    for v, cor, rot in [(irr, CORAL, f"Irrelevantes (nota 0) · {len(irr)} pares"),
                        (rel, VERDE, f"Relevantes (nota 2) · {len(rel)} pares")]:
        if not len(v):
            continue
        pesos = np.full(len(v), 100.0 / len(v))
        ax.hist(v, bins=bins, weights=pesos, color=cor, alpha=0.18)
        ax.hist(v, bins=bins, weights=pesos, histtype="step", color=cor, lw=2, label=rot)
    topo = ax.get_ylim()[1] * 1.25
    ax.set_ylim(0, topo)
    ax.axvline(min_score_rerank, color=TEXTO, lw=1.3, ls="--")
    ax.text(min_score_rerank - 0.15, topo * 0.97, f"{br(min_score_rerank, 1)}: descarta\na evidência",
            fontsize=9, color=TEXTO, va="top", ha="right")
    ax.axvline(min_score_rerank_top, color=TEXTO, lw=1.3, ls=":")
    ax.text(min_score_rerank_top + 0.15, topo * 0.97, f"{br(min_score_rerank_top, 1)}: recusa se a\nmelhor ficar abaixo",
            fontsize=9, color=TEXTO, va="top", ha="left")
    manteve = (rel >= min_score_rerank).mean() * 100 if len(rel) else float("nan")
    cortou = (irr < min_score_rerank).mean() * 100 if len(irr) else float("nan")
    ax.set_xlabel("Nota do cross-encoder (re-ranking) para o par pergunta × avaliação")
    ax.set_ylabel("% dos pares do grupo")
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda v, _: br(v, 0)))
    for lado in ["top", "right"]:
        ax.spines[lado].set_visible(False)
    ax.yaxis.grid(True, color=GRADE, lw=0.8)
    ax.set_axisbelow(True)
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, frameon=False, fontsize=9.5)
    _titulo(fig, "Calibração das travas de evidência",
            f"Com o limiar {br(min_score_rerank, 1)}: {br(manteve, 0)}% das avaliações relevantes ficam e "
            f"{br(cortou, 0)}% das irrelevantes saem")
    fig.tight_layout(rect=(0, 0, 1, 0.80))
    return salvar(fig, nome)
