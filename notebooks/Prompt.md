# Contexto e Pedido de Análise Técnica — Tech Challenge Fase 4 (Pós Tech AI Scientist - FIAP)

Atue como um **Arquiteto Sênior de Dados, NLP, RAG e LLMOps** e avaliador técnico rigoroso. Quero que você faça uma análise crítica completa do meu projeto de **Voice of Customer (VoC) Intelligence com RAG**, aponte gaps técnicos em relação às boas práticas de mercado e ao currículo da FIAP, e sugira evoluções concretas para deixá-lo pronto para entrega com nível máximo de qualidade.

---

## 1. Escopo e Ambiente do Projeto
- **Objetivo:** Construir uma solução ponta a ponta de inteligência de Voice of Customer (VoC) sobre avaliações de e-commerce usando arquitetura Medalhão (Lakehouse) + Pipeline RAG auditável com citações e guardrails.
- **Dataset:** *Brazilian E-Commerce Public Dataset by Olist* (`olistbr/brazilian-ecommerce`, Kaggle).
- **Plataforma:** 100% desenvolvido no **Databricks Free Edition** (CPU), integrado ao **GitHub** (repositório `voice-of-customer`, pasta `notebooks/`).
- **Boas práticas de versionamento:** Nenhum CSV é versionado no Git. A ingestão baixa os dados direto do Kaggle via `kagglehub` usando `dbutils.widgets` para credenciais (sem expor chaves no código).
- **LLM escolhido:** **Google Gemini API** (camada gratuita via Google AI Studio, modelo `gemini-2.5-flash`, SDK `google-genai`), com chave inserida via `dbutils.widgets` e modo *fallback* extrativo caso o avaliador rode sem chave.

---

## 2. O que já foi implementado (Notebook a Notebook)

### `01_ingestao_bronze.ipynb` (Concluído e validado)
- Instalação de `kagglehub` e download completo dos 9 CSVs da Olist.
- Leitura com PySpark (`header=true`, `inferSchema=true`, `multiLine=true`, `escape='"'`) para não quebrar colunas com comentários multilinhas ou aspas.
- Adição de metadados de auditoria (`_data_ingestao`, `_arquivo_origem`) e gravação em **Delta Lake** no schema `bronze`:
  - `bronze.olist_customers` (99.441 linhas)
  - `bronze.olist_geolocation` (1.000.163 linhas)
  - `bronze.olist_order_items` (112.650 linhas)
  - `bronze.olist_order_payments` (103.886 linhas)
  - `bronze.olist_order_reviews` (99.224 linhas)
  - `bronze.olist_orders` (99.441 linhas)
  - `bronze.olist_products` (32.951 linhas)
  - `bronze.olist_sellers` (3.095 linhas)
  - `bronze.product_category_name_translation` (71 linhas)

### `02_transformacao_silver.ipynb` (Concluído e validado)
- Filtragem de avaliações com `review_comment_message` não nulo/não vazio e deduplicação por `review_id` mantendo o `review_answer_timestamp` mais recente.
- Normalização leve apenas de espaços/quebras de linha (preservando acentuação, pontuação e caixa original para não perder sinal semântico/sentimento nos embeddings), criando `texto_completo` (título + mensagem).
- Enriquecimento sem duplicar granularidade (agregação prévia de `order_items` + `products` + `translation` por `order_id` + join com `orders`), calculando `dias_atraso` e `entregue_com_atraso`.
- Tabela Delta gerada: `silver.reviews_enriquecidas` (**40.641 linhas exatas**, 1 linha = 1 `review_id`).
- **Principais achados já validados na Silver:**
  - Nota 1: 8.640 reviews | 27,73% com atraso | Ticket médio R$ 172,04
  - Nota 2: 2.118 reviews | 16,10% com atraso | Ticket médio R$ 153,35
  - Nota 3: 3.528 reviews | 9,89% com atraso | Ticket médio R$ 137,12
  - Nota 4: 5.935 reviews | 4,08% com atraso | Ticket médio R$ 137,03
  - Nota 5: 20.420 reviews | 2,05% com atraso | Ticket médio R$ 141,23
  - Top categorias em volume de comentários: `cama_mesa_banho` (4.191, nota média 3,63), `beleza_saude` (3.317, média 3,77), `esporte_lazer` (2.908, média 3,74), `informatica_acessorios` (2.687, média 3,52) e `moveis_decoracao` (2.499, média 3,56).

### `03_modelagem_gold.ipynb` (Concluído)
- `gold.reviews_rag_base`: cria `documento_rag` combinando contexto estruturado (`Categoria | Nota | Status de entrega/atraso | Avaliação`) e mantém `texto_completo` separado para citação literal.
- Tabelas agregadas para BI e storytelling executivo: `gold.kpis_por_categoria` (nota média, % detratores, % promotores, % atraso, média dias atraso, receita e ticket médio) e `gold.kpis_atraso_vs_nota`.

### `04_embeddings_e_faiss.ipynb` (Concluído em modo amostra)
- Modelo multilíngue: `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` (384 dimensões), com widget `limite_amostra` (testado com 5.000 reviews; configurável para `0` = todas as 40.641).
- Vetores normalizados L2 (`normalize_embeddings=True`) indexados em `faiss.IndexFlatIP` (equivalente a similaridade de cosseno).
- Artefatos salvos em `/tmp/rag_olist/` (`reviews_faiss.index` e `reviews_metadata.parquet`).

### `05_pipeline_rag_e_guardrails.ipynb` (Versão atual em refinamento)
- Retriever semântico via FAISS com filtros por metadados (`nota_max`, `categoria`, `apenas_atraso`) e corte por `threshold` de similaridade.
- Integração com **Gemini API** (`gemini-2.5-flash`, `temperature=0.1`) e `SYSTEM_PROMPT` rígido exigindo:
  - Grounding exclusivo nas evidências recuperadas.
  - Citação obrigatória no formato `[review_id | Nota X/5]`.
  - Resposta estruturada em Markdown (*Resumo Executivo*, *Principais Padrões Identificados*, *Evidências de Destaque*, *Recomendação Prática*).
  - Recusa explícita quando não há evidências suficientes ou a pergunta está fora de escopo.
- Observabilidade inicial: geração de *traces* (`trace_id`, latência de retrieval, latência de LLM, tokens de entrada/saída, status do guardrail, similaridade média) persistidos na tabela Delta `gold.rag_observability_logs`.

---

## 3. Pontos que quero que você analise em profundidade

Faça uma revisão crítica e estruturada cobrindo os seguintes pontos:

![1](path). **Alinhamento com o padrão avançado de RAG (FIAP):**
   - Onde o pipeline atual ainda está "simples" e como evoluí-lo de forma viável no **Databricks Free Edition (CPU)**?
   - Avalie a inclusão de **Busca Híbrida** (lexical BM25 + vetorial FAISS com Reciprocal Rank Fusion / RRF) e **Re-ranking** (ex.: Cross-Encoder multilíngue leve).
   - Como estruturar uma **rotina de avaliação quantitativa do RAG** (métricas como `Recall@k`, `Precision@k`, `Faithfulness`, `Answer Relevancy` ou LLM-as-a-Judge usando o próprio Gemini com um pequeno *golden dataset* de perguntas)?

2. **Engenharia, Persistência e Reprodutibilidade no Databricks Free:**
   - Avalie o risco de salvar o índice FAISS em `/tmp/rag_olist` (armazenamento efêmero do cluster) e sugira a melhor alternativa persistente no Databricks Free (ex.: Unity Catalog Volumes ou persistir embeddings em tabela Delta).
   - Avalie o trade-off entre rodar com amostra (5.000) vs. base completa (40.641) em CPU e como otimizar o tempo de geração de embeddings.

3. **Qualidade das Respostas, Grounding e Guardrails:**
   - Critique o `SYSTEM_PROMPT` atual, a formatação das respostas e a estratégia de `threshold` único de similaridade.
   - Sugira melhorias contra prompt injection, alucinação sutil (ex.: validação programática se os `review_id` citados pelo LLM realmente pertencem aos documentos recuperados) e tratamento de limites da API gratuita do Gemini (*rate limit / retry*).

4. **Observabilidade e Rastreabilidade:**
   - Critique o esquema atual de `gold.rag_observability_logs` e proponha o que mais deve ser rastreado (ex.: prompts versionados, `review_ids` recuperados vs. citados, taxa de grounding, custo/latência p95, integração com MLflow no Databricks se aplicável).

5. **Plano de Ação Priorizado + Estrutura do `README.md`:**
   - Entregue um plano priorizado em: **(a) Obrigatório antes da entrega**, **(b) Diferencial de alto impacto para nota máxima** e **(c) Opcional / overkill para o escopo**.
   - Sugira a estrutura ideal do `README.md` (incluindo tutorial de reprodução no Databricks Free + criação da chave gratuita do Gemini) para facilitar a correção pelo avaliador.