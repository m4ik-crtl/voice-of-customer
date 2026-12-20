"""Pipeline RAG de Voice of Customer: guardrails → interpretação (self-query + multi-query) → recuperação híbrida
com re-ranking → travas de evidência → geração com citações → validação → log.

Usado pelos notebooks 05 (demonstração), 06 (avaliação) e 07 (conversa com o agente).
"""
import json
import re
import time
import uuid
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

import pandas as pd
from pydantic import BaseModel

from .busca import STATUS_VALIDOS, STOPWORDS_PT
from .guardrails import mascarar_pii, normalizar, verificar_entrada
from .llm import TodosModelosFalharam
from .observabilidade import enviar_traces, gravar_linha_delta, traceable
from .prompts import PROMPT_VERSION, SYSTEM_RESPOSTA, system_interpretacao


# ------------------------------------------------------------------------------------------------- configuração
@dataclass
class ConfigPipeline:
    estrategia_busca: str = "hibrida_rerank"
    threshold: float = 0.40              # cosseno mínimo (trava contra evidências muito distantes)
    min_score_rerank: float = -3.0       # nota mínima do cross-encoder para uma evidência entrar no contexto
    min_score_rerank_top: float = -1.0   # se a MELHOR evidência ficar abaixo disto: "evidência insuficiente"
    min_evidencias: int = 3
    top_k: int = 8
    pool: int = 30
    tabela_logs: str = "gold.rag_observability_logs"


# ------------------------------------------------------------------------------------------------- schemas (saída JSON do LLM)
class Filtros(BaseModel):
    nota_min: int
    nota_max: int
    categoria: str
    status_entrega: str
    ano_compra: int


class Interpretacao(BaseModel):
    no_escopo: bool
    motivo: str
    intencao: str
    consultas_busca: list[str]
    filtros: Filtros


class Padrao(BaseModel):
    titulo: str
    descricao: str
    evidencias: list[str]


class Destaque(BaseModel):
    evidencia: str
    trecho: str
    por_que: str


class RespostaVoC(BaseModel):
    evidencia_suficiente: bool
    resumo_executivo: str
    padroes: list[Padrao]
    destaques: list[Destaque]
    recomendacao: str
    limitacoes: str


# ------------------------------------------------------------------------------------------------- modo sem LLM
CONSULTAS_RECLAMACOES = ["o produto atrasou e não chegou no prazo", "o produto veio com defeito e de má qualidade",
                         "recebi o produto errado, diferente do anúncio", "o vendedor não responde e não resolve o problema"]
CONSULTAS_ELOGIOS = ["chegou muito rápido, antes do prazo", "produto de excelente qualidade",
                     "produto igual ao anúncio, recomendo", "ótimo atendimento do vendedor"]
CONSULTAS_ENTREGA = ["o produto atrasou e não chegou no prazo", "o produto chegou danificado e a caixa amassada",
                     "não recebi o pedido até hoje"]
PALAVRAS_GENERICAS = set("""o a os as que quais qual quem como onde e de da do das dos em no na nos nas por para com sobre mais
sao foram ser tem ha existe existem principais principal maiores problemas problema relatados relatam relatado relatos
reclamacoes reclamam reclamacao clientes cliente consumidores avaliacoes avaliacao padroes padrao identificados podem
pode insatisfeitos insatisfacao satisfeitos aspectos experiencia compra compras elogiados elogiam elogios elogio
mais produtos produto suas seus sua seu nessas nesses geral mencionam dizem falam acham""".split()) | STOPWORDS_PT

ROTULO_ENTREGA = {"atrasado": "entregue com atraso de {dias} dias", "no_prazo": "entregue no prazo",
                  "nao_entregue": "pedido não entregue", "cancelado": "pedido cancelado"}


def _schema_log():
    from pyspark.sql.types import (ArrayType, BooleanType, DoubleType, IntegerType, StringType, StructField,
                                   StructType, TimestampType)
    S, I, D, B = StringType(), IntegerType(), DoubleType(), BooleanType()
    campos = [("trace_id", S), ("timestamp_utc", TimestampType()), ("pergunta", S), ("prompt_version", S), ("modo", S),
              ("modelo_interpretacao", S), ("modelo_resposta", S), ("historico_modelos", S), ("no_escopo", B),
              ("intencao", S), ("consulta_busca", S), ("filtros", S), ("status", S), ("threshold", D), ("top_k", I),
              ("n_candidatos_filtro", I), ("n_evidencias", I), ("sim_max", D), ("sim_media", D), ("sim_min", D),
              ("review_ids_recuperados", ArrayType(S)), ("review_ids_citados", ArrayType(S)),
              ("n_citacoes_invalidas", I), ("n_trechos_nao_literais", I), ("taxa_grounding", D),
              ("latencia_interpretacao_ms", I), ("latencia_retrieval_ms", I), ("latencia_geracao_ms", I),
              ("latencia_total_ms", I), ("tokens_entrada", I), ("tokens_saida", I), ("erro", S), ("resposta_md", S),
              ("estrategia_busca", S), ("rerank_max", D), ("origem", S), ("sessao_id", S)]
    return StructType([StructField(n, t) for n, t in campos])


class PipelineVoC:
    def __init__(self, df_docs, buscador, llm=None, config: ConfigPipeline = None, spark=None):
        self.df = df_docs.reset_index(drop=True)
        self.buscador = buscador
        self.llm = llm
        self.cfg = config or ConfigPipeline()
        self.spark = spark
        self.categorias = sorted(c for c in set(buscador.cats) if c)
        self.anos_validos = sorted(int(a) for a in set(buscador.ano) if a > 0)
        self.system_interpretacao = system_interpretacao(self.categorias)
        self._schema = None

    # --------------------------------------------------------------------------------------------- interpretação
    def interpretar_por_regras(self, pergunta: str) -> dict:
        t = normalizar(pergunta)
        nota_min, nota_max = 1, 5
        if re.search(r"reclama|problema|insatisf|nota baixa|negativ|ruim|pior|queixa", t):
            nota_max, intencao = 2, "reclamacoes"
        elif re.search(r"elogi|positiv|satisf|gost|valoriz|melhor", t):
            nota_min, intencao = 4, "elogios"
        else:
            intencao = "tema_especifico"
        palavras, categoria = set(t.split()), ""
        for c in sorted(self.categorias, key=len, reverse=True):
            if set(c.split("_")) <= palavras:
                categoria = c
                break
        vocab = r"client|avalia|compra|entreg|prazo|produt|qualidad|atend|vendedor|loja|pedido|frete|embalag|reclama|elogi|nota|experienc|insatisf|satisf"
        no_escopo = bool(re.search(vocab, t))
        status = ("atrasado" if re.search(r"atras|demor", t)
                  else "nao_entregue" if re.search(r"nao (chegou|recebi|foi entregue)|nao entreg", t)
                  else "cancelado" if re.search(r"cancel", t) else "")
        if status == "atrasado":
            consultas = ["o produto atrasou e não chegou no prazo", "demorou muito para entregar"]
        elif status == "nao_entregue":
            consultas = ["não recebi o produto, o pedido não foi entregue"]
        elif intencao == "reclamacoes" and re.search(r"entreg|prazo", t):
            consultas = CONSULTAS_ENTREGA
        elif intencao in ("reclamacoes", "elogios") and not (palavras - PALAVRAS_GENERICAS - set(categoria.split("_"))):
            consultas = CONSULTAS_RECLAMACOES if intencao == "reclamacoes" else CONSULTAS_ELOGIOS
        else:
            consultas = [pergunta]
        m = re.search(r"\b201[678]\b", t)
        return {"no_escopo": no_escopo, "motivo": "interpretação por regras (modo sem LLM)",
                "intencao": intencao if no_escopo else "fora_de_escopo", "consultas_busca": consultas,
                "filtros": {"nota_min": nota_min, "nota_max": nota_max, "categoria": categoria,
                            "status_entrega": status, "ano_compra": int(m.group(0)) if m else 0}}

    def sanear_filtros(self, f: dict) -> dict:
        nota_min = min(max(int(f.get("nota_min", 1) or 1), 1), 5)
        nota_max = min(max(int(f.get("nota_max", 5) or 5), 1), 5)
        if nota_min > nota_max:
            nota_min, nota_max = 1, 5
        categoria = str(f.get("categoria", "") or "").strip()
        status = str(f.get("status_entrega", "") or "").strip()
        try:
            ano = int(f.get("ano_compra", 0) or 0)
        except (TypeError, ValueError):
            ano = 0
        return {"nota_min": nota_min, "nota_max": nota_max,
                "categoria": categoria if categoria in self.categorias else "",
                "status_entrega": status if status in STATUS_VALIDOS else "",
                "ano_compra": ano if ano in self.anos_validos else 0}

    @traceable(run_type="chain", name="interpretar_pergunta")
    def interpretar(self, pergunta: str, historico: list = None):
        t0 = time.time()
        info = {"modelo": None, "tokens_entrada": 0, "tokens_saida": 0, "historico": []}
        interp = None
        if self.llm is not None:
            contexto = ""
            if historico:
                linhas = [f"- Pergunta: {h['pergunta']} | filtros: {h.get('filtros', '')}" for h in historico[-3:]]
                contexto = "CONVERSA ANTERIOR:\n" + "\n".join(linhas) + "\n\n"
            try:
                r = self.llm.gerar_json(f"{contexto}Pergunta: {pergunta}", self.system_interpretacao, Interpretacao,
                                        temperature=0.0)
                interp = r["dados"]
                info = {k: r[k] for k in info}
            except TodosModelosFalharam as e:
                info["historico"] = e.historico
        if interp is None:
            interp = self.interpretar_por_regras(pergunta)
        interp["filtros"] = self.sanear_filtros(interp.get("filtros", {}))
        consultas = [str(c).strip() for c in (interp.get("consultas_busca") or []) if str(c).strip()]
        interp["consultas_busca"] = list(dict.fromkeys(consultas))[:4] or [pergunta]
        info["ms"] = int((time.time() - t0) * 1000)
        return interp, info

    # --------------------------------------------------------------------------------------------- recuperação
    @traceable(run_type="retriever", name="recuperar_evidencias")
    def recuperar(self, consultas: list, filtros: dict, k_rrf: int = 60):
        cfg = self.cfg
        stats = {"n_candidatos_filtro": 0, "ms": 0, "ms_rerank": 0, "sim_max": None, "rerank_max": None}
        fusao, detalhes = {}, {}
        for consulta in consultas:
            resultados, info = self.buscador.buscar(consulta, filtros, k=cfg.pool, estrategia=cfg.estrategia_busca, pool=cfg.pool)
            stats["n_candidatos_filtro"] = info["n_candidatos_filtro"]
            stats["ms"] += info["ms"]
            stats["ms_rerank"] += info["ms_rerank"]
            validos = [r for r in resultados if r["similaridade"] >= cfg.threshold
                       and (r["score_rerank"] is None or r["score_rerank"] >= cfg.min_score_rerank)]
            for r in resultados:
                stats["sim_max"] = max(stats["sim_max"] or -1, r["similaridade"])
                if r["score_rerank"] is not None:
                    stats["rerank_max"] = max(stats["rerank_max"] if stats["rerank_max"] is not None else -99, r["score_rerank"])
            for pos, r in enumerate(validos, start=1):
                fusao[r["idx"]] = fusao.get(r["idx"], 0.0) + 1.0 / (k_rrf + pos)
                if r["idx"] not in detalhes or (r["score_rerank"] or 0) > (detalhes[r["idx"]]["score_rerank"] or 0):
                    detalhes[r["idx"]] = dict(r, consulta=consulta)
        linhas, vistos = [], set()
        for i in sorted(fusao, key=lambda x: -fusao[x]):
            if self.buscador.texto_norm[i] in vistos:
                continue
            vistos.add(self.buscador.texto_norm[i])
            r, d = detalhes[i], self.df.iloc[i]
            linhas.append({
                "rotulo": f"E{len(linhas) + 1}", "similaridade": r["similaridade"], "score_bm25": r["score_bm25"],
                "score_rerank": r["score_rerank"], "consulta": r["consulta"], "review_id": d["review_id"],
                "nota": int(d["review_score"]),
                "categoria": d["categoria_principal"] if pd.notna(d["categoria_principal"]) else "não informada",
                "atraso": bool(d["entregue_com_atraso"]) if pd.notna(d["entregue_com_atraso"]) else False,
                "dias_atraso": None if pd.isna(d["dias_atraso"]) else int(d["dias_atraso"]),
                "status_entrega": str(self.buscador.status[i]),
                "comentario": mascarar_pii(d["texto_completo"]),
            })
            if len(linhas) >= cfg.top_k:
                break
        return pd.DataFrame(linhas), stats

    # --------------------------------------------------------------------------------------------- geração e validação
    @staticmethod
    def montar_contexto(ev: pd.DataFrame) -> str:
        blocos = []
        for _, r in ev.iterrows():
            entrega = ROTULO_ENTREGA.get(r["status_entrega"], "situação não informada").format(dias=r["dias_atraso"])
            texto = str(r["comentario"]).replace("<", "‹").replace(">", "›")
            blocos.append(f'<evidencia rotulo="{r["rotulo"]}" nota="{r["nota"]}/5" categoria="{r["categoria"]}" '
                          f'entrega="{entrega}">\n{texto}\n</evidencia>')
        return "\n".join(blocos)

    @traceable(run_type="chain", name="gerar_resposta")
    def gerar(self, pergunta: str, filtros: dict, ev: pd.DataFrame) -> dict:
        prompt = (f"PERGUNTA: {pergunta}\nFILTROS APLICADOS NA BUSCA: {json.dumps(filtros, ensure_ascii=False)}\n\n"
                  f"EVIDÊNCIAS ({len(ev)}):\n{self.montar_contexto(ev)}")
        return self.llm.gerar_json(prompt, SYSTEM_RESPOSTA, RespostaVoC, temperature=0.1)

    @staticmethod
    def _norm_trecho(t: str) -> str:
        return re.sub(r"\s+", " ", str(t).strip().strip('"“”').lower())

    def validar(self, dados: dict, ev: pd.DataFrame) -> dict:
        validos = set(ev["rotulo"])
        textos = dict(zip(ev["rotulo"], ev["comentario"].map(self._norm_trecho)))
        invalidas, nao_literais, citados, padroes, destaques = 0, 0, set(), [], []
        for p in dados.get("padroes", []) or []:
            evs = [e.strip() for e in p.get("evidencias", []) or []]
            ok = [e for e in evs if e in validos]
            invalidas += len(evs) - len(ok)
            if ok:
                p["evidencias"] = list(dict.fromkeys(ok))
                citados.update(ok)
                padroes.append(p)
        for d in dados.get("destaques", []) or []:
            rot = str(d.get("evidencia", "")).strip()
            if rot not in validos:
                invalidas += 1
                continue
            trecho = self._norm_trecho(d.get("trecho", "")).rstrip(".…")
            if not trecho or trecho not in textos[rot]:
                nao_literais += 1
                continue
            citados.add(rot)
            destaques.append(d)
        dados["padroes"], dados["destaques"] = padroes, destaques
        return {"dados": dados, "ids_citados": sorted(citados, key=lambda x: int(x[1:])),
                "n_citacoes_invalidas": invalidas, "n_trechos_nao_literais": nao_literais,
                "taxa_grounding": round(len(citados) / len(validos), 3) if validos else 0.0}

    @staticmethod
    def citar(rotulo: str, ev: pd.DataFrame) -> str:
        r = ev.loc[ev["rotulo"] == rotulo].iloc[0]
        return f"[{r['review_id']} | Nota {r['nota']}/5]"

    def renderizar_markdown(self, dados: dict, ev: pd.DataFrame) -> str:
        out = ["### Resumo Executivo", dados.get("resumo_executivo", "").strip(), "", "### Principais Padrões Identificados"]
        for i, p in enumerate(dados["padroes"], 1):
            out.append(f"{i}. **{p['titulo']}** — {p['descricao']} " + " ".join(self.citar(e, ev) for e in p["evidencias"]))
        if dados["destaques"]:
            out += ["", "### Evidências de Destaque"]
            for d in dados["destaques"]:
                out.append(f"- \"{d['trecho']}\" {self.citar(d['evidencia'], ev)} — {d['por_que']}")
        out += ["", "### Recomendação Prática", dados.get("recomendacao", "").strip()]
        if dados.get("limitacoes", "").strip():
            out += ["", "### Limitações", dados["limitacoes"].strip()]
        return "\n".join(out)

    @staticmethod
    def resposta_extrativa(ev: pd.DataFrame) -> str:
        situacao = ", ".join(f"{k} {v}" for k, v in ev["status_entrega"].value_counts().items())
        linhas = ["### Resumo (modo extrativo, sem LLM)",
                  f"Foram recuperadas **{len(ev)} avaliações** relevantes (nota média **{ev['nota'].mean():.2f}/5**; "
                  f"situação da entrega: {situacao}). Os relatos abaixo são as evidências mais próximas da pergunta:", ""]
        linhas += [f"- \"{r['comentario']}\" [{r['review_id']} | Nota {r['nota']}/5]" for _, r in ev.iterrows()]
        return "\n".join(linhas)

    # --------------------------------------------------------------------------------------------- orquestração
    def gravar_log(self, registro: dict):
        if self.spark is None:
            return
        if self._schema is None:
            self._schema = _schema_log()
        gravar_linha_delta(self.spark, self.cfg.tabela_logs, registro, self._schema)

    @traceable(run_type="chain", name="responder_voc")
    def responder(self, pergunta: str, filtros_manuais: dict = None, historico: list = None,
                  registrar_log: bool = True, origem: str = "notebook_05", sessao_id: str = None) -> dict:
        cfg, t_inicio = self.cfg, time.time()
        log = {"trace_id": str(uuid.uuid4()), "timestamp_utc": datetime.now(timezone.utc).replace(tzinfo=None),
               "pergunta": pergunta, "prompt_version": PROMPT_VERSION, "modo": "llm" if self.llm else "extrativo",
               "estrategia_busca": cfg.estrategia_busca, "threshold": float(cfg.threshold), "top_k": int(cfg.top_k),
               "tokens_entrada": 0, "tokens_saida": 0, "latencia_geracao_ms": 0, "n_evidencias": 0,
               "n_citacoes_invalidas": 0, "n_trechos_nao_literais": 0, "review_ids_recuperados": [],
               "review_ids_citados": [], "origem": origem, "sessao_id": sessao_id}
        historico_modelos, estado = [], {"ev": pd.DataFrame(), "filtros": None}

        def finalizar(status, resposta_md, erro=None):
            log.update(status=status, resposta_md=resposta_md, erro=erro,
                       historico_modelos=json.dumps(historico_modelos, ensure_ascii=False),
                       latencia_total_ms=int((time.time() - t_inicio) * 1000))
            if registrar_log:
                self.gravar_log(log)
            enviar_traces()
            return {"pergunta": pergunta, "status": status, "resposta": resposta_md, "evidencias": estado["ev"],
                    "filtros": estado["filtros"], "log": log}

        # 1) guardrails de entrada (regras, valem com e sem LLM)
        bloqueio = verificar_entrada(pergunta)
        if bloqueio:
            log.update(no_escopo=False, intencao="bloqueada")
            return finalizar(*bloqueio)

        # 2) transformação da pergunta
        interp, info_i = self.interpretar(pergunta, historico)
        historico_modelos += [dict(h, etapa="interpretacao") for h in info_i["historico"]]
        filtros = dict(interp["filtros"])
        if filtros_manuais:
            filtros = self.sanear_filtros({**filtros, **filtros_manuais})
        estado["filtros"] = filtros
        log.update(no_escopo=bool(interp["no_escopo"]), intencao=interp.get("intencao"),
                   consulta_busca=" | ".join(interp["consultas_busca"]), filtros=json.dumps(filtros, ensure_ascii=False),
                   modelo_interpretacao=info_i["modelo"], latencia_interpretacao_ms=info_i["ms"],
                   tokens_entrada=info_i["tokens_entrada"], tokens_saida=info_i["tokens_saida"])
        if not interp["no_escopo"]:
            return finalizar("fora_de_escopo", "⚠️ Esta pergunta está fora do escopo da base de conhecimento, que contém "
                             f"apenas avaliações de clientes sobre suas compras. Motivo: {interp.get('motivo', '')}")

        # 3) recuperação
        ev, st = self.recuperar(interp["consultas_busca"], filtros)
        estado["ev"] = ev
        log.update(n_candidatos_filtro=st["n_candidatos_filtro"], latencia_retrieval_ms=st["ms"], n_evidencias=len(ev),
                   sim_max=st["sim_max"], rerank_max=st["rerank_max"])
        if len(ev):
            log.update(sim_media=round(float(ev["similaridade"].mean()), 4), sim_min=float(ev["similaridade"].min()),
                       review_ids_recuperados=ev["review_id"].tolist())

        # 4) travas de evidência
        if st["rerank_max"] is not None and st["rerank_max"] < cfg.min_score_rerank_top:
            return finalizar("sem_evidencia_suficiente",
                             "⚠️ Não há evidências suficientes na base para responder com segurança: a avaliação mais "
                             f"pertinente recebeu nota {st['rerank_max']:.2f} no re-ranking (mínimo: {cfg.min_score_rerank_top}). "
                             "As avaliações encontradas tratam de temas próximos, mas não do que foi perguntado.")
        if len(ev) < cfg.min_evidencias:
            return finalizar("sem_evidencia_suficiente",
                             f"⚠️ Não há evidências suficientes na base para responder com segurança: {len(ev)} avaliação(ões) "
                             f"passaram pelas travas de qualidade (mínimo exigido: {cfg.min_evidencias}; filtros: {filtros}). "
                             "Tente ampliar a pergunta ou remover filtros.")

        # 5) geração
        if self.llm is None:
            return finalizar("respondida_extrativa", self.resposta_extrativa(ev))
        t_g = time.time()
        try:
            r = self.gerar(pergunta, filtros, ev)
        except TodosModelosFalharam as e:
            historico_modelos += [dict(h, etapa="resposta") for h in e.historico]
            log.update(latencia_geracao_ms=int((time.time() - t_g) * 1000), modo="extrativo_fallback")
            return finalizar("erro_llm_fallback_extrativo", self.resposta_extrativa(ev), erro="todos os modelos falharam")
        historico_modelos += [dict(h, etapa="resposta") for h in r["historico"]]
        log.update(modelo_resposta=r["modelo"], latencia_geracao_ms=int((time.time() - t_g) * 1000),
                   tokens_entrada=log["tokens_entrada"] + r["tokens_entrada"],
                   tokens_saida=log["tokens_saida"] + r["tokens_saida"])

        # 6) validação das citações
        v = self.validar(r["dados"], ev)
        log.update(review_ids_citados=ev.loc[ev["rotulo"].isin(v["ids_citados"]), "review_id"].tolist(),
                   n_citacoes_invalidas=v["n_citacoes_invalidas"], n_trechos_nao_literais=v["n_trechos_nao_literais"],
                   taxa_grounding=v["taxa_grounding"])
        dados = v["dados"]
        if not dados.get("evidencia_suficiente", True) or not dados["padroes"]:
            return finalizar("sem_evidencia_suficiente", "⚠️ As avaliações recuperadas não sustentam uma resposta para "
                             "esta pergunta.\n\n" + str(dados.get("limitacoes", "")).strip())
        return finalizar("respondida", self.renderizar_markdown(dados, ev))

    def descrever(self) -> dict:
        return {**asdict(self.cfg), "prompt_version": PROMPT_VERSION, "modo": "llm" if self.llm else "extrativo",
                "n_documentos": len(self.df), "n_categorias": len(self.categorias)}
