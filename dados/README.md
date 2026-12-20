# Dados exportados pelos notebooks

Os arquivos desta pasta são gerados pelos próprios notebooks (função `exportar_csv` do módulo `src/voc_rag/exportacao.py`) a partir das tabelas Delta do Databricks. Eles existem para que o avaliador possa inspecionar cada camada direto no GitHub, sem precisar executar nada. Arquivos `*_amostra.csv` são versões pequenas, que o GitHub exibe como tabela no navegador.

| Pasta | Arquivo | Origem | Conteúdo |
|---|---|---|---|
| `bronze/` | `amostra_<tabela>.csv` | notebook 01 | 1.000 linhas de cada uma das 9 tabelas brutas da Olist (+ metadados `_data_ingestao` e `_arquivo_origem`). A Bronze completa é uma cópia fiel do dataset público do Kaggle e não é versionada (a tabela de geolocalização sozinha passa de 100 MB, o limite de arquivo do GitHub). |
| `silver/` | `reviews_enriquecidas.csv` | notebook 02 | 40.518 avaliações com comentário (1 linha = 1 `review_id`), texto limpo, categoria principal, situação da entrega (`no_prazo`, `atrasado`, `nao_entregue`, `cancelado`), dias de atraso, valores e período da compra. |
| `gold/` | `reviews_rag_base.csv` | notebook 03 | Base de conhecimento do RAG: `texto_completo` (citação literal) e `documento_rag` (contexto estruturado + avaliação, usado nos embeddings). |
| `gold/` | `kpis_por_categoria.csv`, `kpis_status_entrega.csv`, `kpis_atraso_vs_nota.csv` | notebook 03 | Indicadores usados no storytelling e pela ferramenta `consultar_indicadores` do agente. |
| `observabilidade/` | `rag_observability_logs.csv` | notebook 05 | Uma linha por pergunta ao pipeline RAG: status, filtros, consultas de busca, IDs recuperados e citados, grounding, latência por etapa, tokens, modelo e histórico da rotação de modelos. |
| `observabilidade/` | `agente_logs.csv` | notebook 07 | Uma linha por turno da conversa com o agente: ferramentas chamadas e o raciocínio de cada passo, modelos, tokens e latência. |
| `avaliacao/` | `julgamentos_relevancia.csv` | notebook 06 | Nota de relevância (0/1/2) dada pelo LLM juiz a cada par consulta × avaliação recuperada. |
| `avaliacao/` | `metricas_por_consulta.csv`, `resultado_estrategias.csv` | notebook 06 | Precision@5, nDCG@10, MRR@10, Recall@10 e latência por consulta e por estratégia de busca. |
| `avaliacao/` | `avaliacao_geracao.csv`, `acerto_comportamento.csv` | notebook 06 | Faithfulness e answer relevancy das respostas; acerto de cada pergunta de teste (responder × recusar). |

Para atualizar: execute os notebooks no Databricks e faça commit/push da pasta `dados/` pela interface Git do Databricks.
