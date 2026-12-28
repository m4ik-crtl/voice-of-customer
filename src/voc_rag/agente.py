"""Agente "Analista VoC" (padrão ReAct + chamada de ferramentas — aula 4 de IA Generativa).

A cada passo o LLM devolve uma decisão em JSON validado por schema; o código executa a ferramenta escolhida e
devolve a observação. Controles de segurança: no máximo `max_passos`, bloqueio de chamada repetida com os mesmos
argumentos, ferramentas com parâmetros validados (enumerações e faixas), guardrails de entrada antes do agente,
validação dos review_ids citados na resposta final e memória de sessão limitada às últimas trocas.

Ferramentas:
- buscar_avaliacoes      -> pipeline RAG completo (evidências + análise com citações validadas)
- consultar_indicadores  -> números das tabelas Gold (consultas pré-definidas, sem SQL livre)
- contar_mencoes         -> quantas avaliações citam um assunto (frequência na base, não só no top-k)
"""
import json
import re
import time
import uuid
from datetime import datetime, timezone

import numpy as np
import pandas as pd
from pydantic import BaseModel

from .busca import tokenizar
from .guardrails import mascarar_pii, verificar_entrada
from .llm import TodosModelosFalharam
from .observabilidade import enviar_traces, gravar_linha_delta, traceable
from .prompts import PROMPT_VERSION, SYSTEM_AGENTE

ACOES = ["buscar_avaliacoes", "consultar_indicadores", "contar_mencoes", "responder_com_busca", "responder", "recusar"]
INDICADORES = ["visao_geral", "por_categoria", "por_status_entrega", "atraso_vs_nota", "evolucao_mensal"]
ORDENACOES = {"volume": ("qtd_reviews", False), "pior_nota": ("nota_media", True),
              "mais_detratores": ("pct_detratores", False), "mais_atraso": ("pct_com_atraso", False)}
RE_REVIEW_ID = re.compile(r"\[([0-9a-f]{32})\s*\|\s*Nota\s*\d/5\]")


class Decisao(BaseModel):
    raciocinio: str
    acao: str
    pergunta_busca: str
    indicador: str
    categoria: str
    ordenar_por: str
    limite: int
    termos: list[str]
    nota_min: int
    nota_max: int
    status_entrega: str
    resposta_final: str


def _tabela_md(df: pd.DataFrame, max_linhas: int = 15) -> str:
    df = df.head(max_linhas)
    cab = "| " + " | ".join(map(str, df.columns)) + " |"
    sep = "|" + "|".join("---" for _ in df.columns) + "|"
    linhas = ["| " + " | ".join("" if pd.isna(v) else (f"{v:,.2f}" if isinstance(v, float) else str(v)) for v in r) + " |"
              for r in df.itertuples(index=False)]
    return "\n".join([cab, sep] + linhas)


class AgenteVoC:
    def __init__(self, pipeline, base_gold: pd.DataFrame, kpis: dict, llm=None, max_passos: int = 4, spark=None,
                 tabela_logs: str = "gold.agente_logs"):
        """base_gold: colunas review_id, review_score, categoria_principal, status_entrega, entregue_com_atraso,
        ano_mes_compra (gold.reviews_rag_base). kpis: {"por_categoria", "por_status_entrega", "atraso_vs_nota"} -> DataFrames."""
        self.pipeline = pipeline
        self.buscador = pipeline.buscador
        self.base = base_gold
        self.kpis = kpis
        self.llm = llm
        self.max_passos = max_passos
        self.spark = spark
        self.tabela_logs = tabela_logs
        self.filtros_fixos = {}   # filtros escolhidos na interface (app): valem para todas as ferramentas do turno
        self.nova_conversa()

    def nova_conversa(self):
        self.sessao_id = str(uuid.uuid4())[:8]
        self.memoria = []   # [{"pergunta", "resposta_resumo", "filtros"}]

    def definir_filtros(self, filtros: dict = None) -> dict:
        """Filtros da interface, já validados. Só ficam os que restringem algo (nota 1–5 e campos vazios saem)."""
        if not filtros:
            self.filtros_fixos = {}
            return {}
        f = self.pipeline.sanear_filtros(filtros)
        self.filtros_fixos = {k: v for k, v in f.items()
                              if not ((k == "nota_min" and v == 1) or (k == "nota_max" and v == 5) or v in ("", 0))}
        return self.filtros_fixos

    # ------------------------------------------------------------------------------------------ ferramentas
    @traceable(run_type="tool", name="buscar_avaliacoes")
    def buscar_avaliacoes(self, pergunta_busca: str) -> dict:
        res = self.pipeline.responder(pergunta_busca, filtros_manuais=self.filtros_fixos or None, historico=self.memoria,
                                      origem="agente_chat", sessao_id=self.sessao_id)
        return res

    @traceable(run_type="tool", name="consultar_indicadores")
    def consultar_indicadores(self, indicador: str, categoria: str = "", ordenar_por: str = "volume", limite: int = 10) -> str:
        b = self.base
        categoria = categoria or self.filtros_fixos.get("categoria", "")
        if categoria and categoria in set(b["categoria_principal"].dropna()):
            b = b[b["categoria_principal"] == categoria]
        limite = int(min(max(limite or 10, 1), 20))
        if indicador == "visao_geral":
            r = pd.DataFrame([{
                "avaliacoes_com_texto": len(b), "nota_media": round(b["review_score"].mean(), 2),
                "pct_detratores_nota_1_2": round(b["review_score"].isin([1, 2]).mean() * 100, 1),
                "pct_promotores_nota_5": round((b["review_score"] == 5).mean() * 100, 1),
                "pct_entregue_com_atraso": round(b["entregue_com_atraso"].fillna(False).astype(bool).mean() * 100, 1),
                "pct_nao_entregue_ou_cancelado": round(b["status_entrega"].isin(["nao_entregue", "cancelado"]).mean() * 100, 1)}])
            titulo = f"Visão geral{' — ' + categoria if categoria else ''} (gold.reviews_rag_base)"
        elif indicador == "por_categoria":
            col, asc = ORDENACOES.get(ordenar_por, ORDENACOES["volume"])
            df = self.kpis["por_categoria"]
            df = df[df["qtd_reviews"] >= 30] if ordenar_por != "volume" else df   # evita categorias com poucas avaliações
            r = df.sort_values(col, ascending=asc)[["categoria_principal", "qtd_reviews", "nota_media", "pct_detratores",
                                                     "pct_promotores", "pct_com_atraso"]].head(limite)
            titulo = f"Categorias ordenadas por {ordenar_por} (gold.kpis_por_categoria{', mínimo de 30 avaliações' if ordenar_por != 'volume' else ''})"
        elif indicador == "por_status_entrega":
            r, titulo = self.kpis["por_status_entrega"], "Nota por situação da entrega (gold.kpis_status_entrega)"
        elif indicador == "atraso_vs_nota":
            r, titulo = self.kpis["atraso_vs_nota"], "Pedidos entregues: atraso × nota (gold.kpis_atraso_vs_nota)"
        elif indicador == "evolucao_mensal":
            g = b.dropna(subset=["ano_mes_compra"]).groupby("ano_mes_compra")
            r = pd.DataFrame({"avaliacoes": g.size(), "nota_media": g["review_score"].mean().round(2),
                              "pct_detratores": (g["review_score"].apply(lambda s: s.isin([1, 2]).mean()) * 100).round(1)}).reset_index()
            r = r[r["avaliacoes"] >= 30]
            titulo = f"Evolução mensal{' — ' + categoria if categoria else ''} (meses com ≥ 30 avaliações)"
        else:
            return f"Indicador inválido: {indicador}. Use um de {INDICADORES}."
        return f"{titulo}\n{_tabela_md(r, 24)}"

    @traceable(run_type="tool", name="contar_mencoes")
    def contar_mencoes(self, termos: list, nota_min: int = 1, nota_max: int = 5, categoria: str = "",
                       status_entrega: str = "") -> str:
        bz = self.buscador
        filtros = self.pipeline.sanear_filtros({"nota_min": nota_min, "nota_max": nota_max, "categoria": categoria,
                                                "status_entrega": status_entrega, "ano_compra": 0, **self.filtros_fixos})
        mascara = bz.mascara(**filtros)
        base_n = int(mascara.sum())
        linhas = []
        for termo in [t for t in termos if str(t).strip()][:6]:
            colunas = [bz.bm25.vocab.get(tk) for tk in tokenizar(termo)]
            if not colunas or None in colunas:
                linhas.append({"termo": termo, "avaliacoes": 0, "pct_da_base_filtrada": 0.0, "nota_media": None, "exemplos": ""})
                continue
            presente = np.ones(bz.bm25.n, dtype=bool)
            for j in colunas:
                col = np.zeros(bz.bm25.n, dtype=bool)
                col[bz.bm25.W[:, j].nonzero()[0]] = True
                presente &= col
            idx = np.where(presente & mascara)[0]
            exemplos = " / ".join(f"\"{mascarar_pii(bz.textos[i])[:90]}\" [{bz.df.at[i, 'review_id']} | Nota {bz.notas[i]}/5]"
                                  for i in idx[:2])
            linhas.append({"termo": termo, "avaliacoes": len(idx),
                           "pct_da_base_filtrada": round(len(idx) / base_n * 100, 2) if base_n else 0.0,
                           "nota_media": round(float(bz.notas[idx].mean()), 2) if len(idx) else None,
                           "exemplos": exemplos})
        df = pd.DataFrame(linhas).sort_values("avaliacoes", ascending=False)
        return (f"Menções na base indexada ({base_n:,} avaliações após filtros {filtros}; contagem por radical das "
                f"palavras do termo, todas presentes no texto):\n{_tabela_md(df)}")

    # ------------------------------------------------------------------------------------------ modo sem LLM
    def _rotear_por_regras(self, pergunta: str):
        """Sem LLM não há agente: um roteador por regras escolhe UMA ferramenta (com o LLM, quem decide é o modelo)."""
        from .guardrails import normalizar
        t = normalizar(pergunta)
        if self.memoria and len(t.split()) <= 6 and re.match(r"^(e|e quanto|e sobre|e na|e no|e em|e para)\b", t):
            # acompanhamento curto ("e em informática?"): herda a pergunta anterior
            pergunta = f"{self.memoria[-1]['pergunta']} ({pergunta})"
            t = normalizar(pergunta)
        categoria = self.filtros_fixos.get("categoria") or next(
            (c for c in sorted(self.pipeline.categorias, key=len, reverse=True) if set(c.split("_")) <= set(t.split())), "")
        m = re.search(r"(mencion\w*|falam de|citam|sobre)\s+(.+)$", pergunta.lower().strip(" ?!."))
        if re.search(r"quant|frequen|mencion", t) and m:
            termos = [x.strip(" ?!.") for x in re.split(r",|;| e | ou ", m.group(2)) if len(x.strip(" ?!.")) > 2][:6]
            if termos:
                return "contar_mencoes", {"termos": termos, "categoria": categoria}
        if re.search(r"categori", t) and re.search(r"pior|melhor|maior|menor|mais|ranking", t):
            ordem = "pior_nota" if re.search(r"pior|menor nota", t) else "mais_atraso" if "atras" in t else \
                    "mais_detratores" if re.search(r"detrator|reclama", t) else "volume"
            return "consultar_indicadores", {"indicador": "por_categoria", "ordenar_por": ordem, "limite": 10}
        if re.search(r"evolu|ao longo|tendencia|mensal|por mes|piorou|melhorou", t):
            return "consultar_indicadores", {"indicador": "evolucao_mensal", "categoria": categoria}
        if re.search(r"situacao da entrega|status da entrega|afeta a nota|atraso afeta|impacto do atraso", t):
            return "consultar_indicadores", {"indicador": "por_status_entrega"}
        if re.search(r"visao geral|nota media geral|quantas avaliacoes", t):
            return "consultar_indicadores", {"indicador": "visao_geral", "categoria": categoria}
        return "buscar_avaliacoes", {"pergunta_busca": pergunta}

    def _executar_sem_llm(self, pergunta: str, turno: dict, motivo: str):
        acao, args = self._rotear_por_regras(pergunta)
        t_p = time.time()
        if acao == "buscar_avaliacoes":
            res = self.buscar_avaliacoes(**args)
            turno["evidencias"] = res["evidencias"]
            resposta, status, filtros, resumo = res["resposta"], res["status"], res.get("filtros"), res["status"]
        else:
            obs = getattr(self, acao)(**args)
            resposta = f"#### Resultado da ferramenta `{acao}`\n\n{obs}\n\n_Modo sem LLM: dados devolvidos pela ferramenta, sem síntese._"
            status, filtros, resumo = "respondida_extrativa", None, obs.split("\n")[0]
        turno["passos"].append({"passo": 1, "acao": acao, "raciocinio": f"{motivo}: roteamento por regras",
                                "argumentos": args, "resumo": resumo, "ms": int((time.time() - t_p) * 1000)})
        return status, resposta, filtros

    # ------------------------------------------------------------------------------------------ ciclo ReAct
    def _prompt(self, pergunta: str, passos: list) -> str:
        partes = []
        if self.memoria:
            partes.append("CONVERSA ANTERIOR (mais recente por último):\n" + "\n".join(
                f"- Usuário: {m['pergunta']}\n  Resposta (resumo): {m['resposta_resumo']}" for m in self.memoria[-3:]))
        partes.append(f"PERGUNTA ATUAL: {pergunta}")
        if self.filtros_fixos:
            partes.append("FILTROS ESCOLHIDOS PELO USUÁRIO NA INTERFACE (já aplicados automaticamente em todas as "
                          f"ferramentas; considere-os na resposta): {json.dumps(self.filtros_fixos, ensure_ascii=False)}")
        if passos:
            partes.append("PASSOS JÁ EXECUTADOS:\n" + "\n\n".join(
                f"[passo {p['passo']}] ação={p['acao']} argumentos={json.dumps(p['argumentos'], ensure_ascii=False)}\n"
                f"OBSERVAÇÃO:\n{p['observacao_llm']}" for p in passos))
        partes.append(f"Categorias válidas: {', '.join(self.pipeline.categorias)}")
        partes.append(f"Decida a próxima ação. Passos restantes: {self.max_passos - len(passos)}.")
        return "\n\n".join(partes)

    def _validar_citacoes(self, texto: str, ids_vistos: set):
        invalidas = [m.group(1) for m in RE_REVIEW_ID.finditer(texto) if m.group(1) not in ids_vistos]
        for rid in invalidas:
            texto = re.sub(r"\[" + rid + r"\s*\|\s*Nota\s*\d/5\]", "[citação removida: não verificada]", texto)
        return texto, len(invalidas)

    @traceable(run_type="chain", name="agente_voc")
    def perguntar(self, pergunta: str, filtros: dict = None) -> dict:
        """filtros (opcional): nota_min, nota_max, categoria, status_entrega, ano_compra escolhidos na interface."""
        t0 = time.time()
        filtros_interface = self.definir_filtros(filtros) if filtros is not None else self.filtros_fixos
        turno = {"sessao_id": self.sessao_id, "turno": len(self.memoria) + 1, "pergunta": pergunta, "passos": [],
                 "evidencias": pd.DataFrame(), "modelos": [], "tokens": 0, "citacoes_invalidas": 0,
                 "filtros_interface": dict(filtros_interface)}

        def concluir(status, resposta_md, filtros=None):
            turno.update(status=status, resposta=resposta_md, latencia_ms=int((time.time() - t0) * 1000))
            resumo = re.sub(r"\[[0-9a-f]{32}[^\]]*\]", "", resposta_md)
            resumo = re.sub(r"\s+", " ", re.sub(r"[#*>|-]", " ", resumo)).strip()[:400]
            self.memoria.append({"pergunta": pergunta, "resposta_resumo": resumo, "filtros": filtros or ""})
            self._gravar_log(turno)
            enviar_traces()
            return turno

        bloqueio = verificar_entrada(pergunta)
        if bloqueio:
            return concluir(*bloqueio)

        if self.llm is None:
            return concluir(*self._executar_sem_llm(pergunta, turno, "sem chave do Gemini"))

        ids_vistos, ultima_busca, chamadas = set(), None, set()
        for passo in range(1, self.max_passos + 1):
            forcar = passo == self.max_passos
            prompt = self._prompt(pergunta, turno["passos"])
            if forcar:
                prompt += "\n\nÚLTIMO PASSO: escolha obrigatoriamente responder_com_busca, responder ou recusar."
            t_p = time.time()
            try:
                r = self.llm.gerar_json(prompt, SYSTEM_AGENTE, Decisao, temperature=0.0)
            except TodosModelosFalharam:
                if ultima_busca is not None:
                    return concluir(ultima_busca["status"], ultima_busca["resposta"], ultima_busca.get("filtros"))
                return concluir(*self._executar_sem_llm(pergunta, turno, "LLM indisponível"))
            d = r["dados"]
            turno["modelos"].append(r["modelo"])
            turno["tokens"] += r["tokens_entrada"] + r["tokens_saida"]
            acao = d.get("acao") if d.get("acao") in ACOES else "responder"
            args = {}
            if acao == "buscar_avaliacoes":
                args = {"pergunta_busca": (d.get("pergunta_busca") or pergunta).strip()}
            elif acao == "consultar_indicadores":
                args = {"indicador": d.get("indicador") if d.get("indicador") in INDICADORES else "visao_geral",
                        "categoria": d.get("categoria", "") if d.get("categoria", "") in self.pipeline.categorias else "",
                        "ordenar_por": d.get("ordenar_por") if d.get("ordenar_por") in ORDENACOES else "volume",
                        "limite": d.get("limite") or 10}
            elif acao == "contar_mencoes":
                args = {"termos": [t for t in (d.get("termos") or []) if str(t).strip()][:6] or [pergunta],
                        "nota_min": d.get("nota_min") or 1, "nota_max": d.get("nota_max") or 5,
                        "categoria": d.get("categoria", ""), "status_entrega": d.get("status_entrega", "")}
            chave = json.dumps([acao, args], sort_keys=True, ensure_ascii=False)
            if acao in ("buscar_avaliacoes", "consultar_indicadores", "contar_mencoes") and (chave in chamadas or forcar):
                acao = "responder_com_busca" if ultima_busca is not None and ultima_busca["status"] == "respondida" else "responder"
            chamadas.add(chave)

            registro = {"passo": passo, "acao": acao, "raciocinio": d.get("raciocinio", ""), "argumentos": args}
            if acao == "buscar_avaliacoes":
                res = self.buscar_avaliacoes(**args)
                ultima_busca = res
                if len(res["evidencias"]):
                    ids_vistos |= set(res["evidencias"]["review_id"])
                    turno["evidencias"] = pd.concat([turno["evidencias"], res["evidencias"]]).drop_duplicates("review_id")
                registro.update(resumo=f"status: {res['status']} · {len(res['evidencias'])} evidências",
                                observacao_llm=f"status: {res['status']}\n{res['resposta'][:3500]}")
            elif acao == "consultar_indicadores":
                obs = self.consultar_indicadores(**args)
                registro.update(resumo=obs.split("\n")[0], observacao_llm=obs)
            elif acao == "contar_mencoes":
                obs = self.contar_mencoes(**args)
                ids_vistos |= set(RE_REVIEW_ID.findall(obs))
                registro.update(resumo=f"termos: {', '.join(args['termos'])}", observacao_llm=obs)
            registro["ms"] = int((time.time() - t_p) * 1000)
            turno["passos"].append(registro)

            if acao == "responder_com_busca":
                if ultima_busca is None:
                    acao = "responder"
                else:
                    return concluir(ultima_busca["status"], ultima_busca["resposta"], ultima_busca.get("filtros"))
            if acao == "recusar":
                return concluir("recusada_pelo_agente", "⚠️ " + (d.get("resposta_final") or "Pergunta fora do escopo da base."))
            if acao == "responder":
                texto, invalidas = self._validar_citacoes(d.get("resposta_final") or "", ids_vistos)
                turno["citacoes_invalidas"] = invalidas
                if not texto.strip() and ultima_busca is not None:
                    return concluir(ultima_busca["status"], ultima_busca["resposta"], ultima_busca.get("filtros"))
                return concluir("respondida", texto or "Não foi possível compor uma resposta.",
                                ultima_busca.get("filtros") if ultima_busca else None)
        return concluir("sem_resposta", "Não foi possível concluir a análise no limite de passos.")

    # ------------------------------------------------------------------------------------------ log
    def _gravar_log(self, turno: dict):
        if self.spark is None:
            return
        from pyspark.sql.types import IntegerType, StringType, StructField, StructType, TimestampType
        schema = StructType([StructField(n, t) for n, t in [
            ("sessao_id", StringType()), ("turno", IntegerType()), ("timestamp_utc", TimestampType()),
            ("pergunta", StringType()), ("status", StringType()), ("passos", StringType()), ("ferramentas", StringType()),
            ("modelos", StringType()), ("tokens", IntegerType()), ("citacoes_invalidas", IntegerType()),
            ("latencia_ms", IntegerType()), ("prompt_version", StringType()), ("resposta_md", StringType())]])
        passos = [{k: v for k, v in p.items() if k != "observacao_llm"} for p in turno["passos"]]
        gravar_linha_delta(self.spark, self.tabela_logs, {
            "sessao_id": turno["sessao_id"], "turno": turno["turno"],
            "timestamp_utc": datetime.now(timezone.utc).replace(tzinfo=None), "pergunta": turno["pergunta"],
            "status": turno["status"], "passos": json.dumps(passos, ensure_ascii=False, default=str),
            "ferramentas": ",".join(p["acao"] for p in turno["passos"]), "modelos": ",".join(turno["modelos"]),
            "tokens": int(turno["tokens"]), "citacoes_invalidas": int(turno["citacoes_invalidas"]),
            "latencia_ms": int(turno["latencia_ms"]), "prompt_version": PROMPT_VERSION, "resposta_md": turno["resposta"]}, schema)
