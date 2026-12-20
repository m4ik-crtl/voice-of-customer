"""Localização do repositório e leitura de credenciais.

Ordem de precedência de cada credencial:
1. variável de ambiente já definida (ex.: Databricks secrets exportados para o ambiente);
2. arquivo credenciais.txt na raiz do repositório (formato CHAVE=valor, veja credenciais.exemplo.txt);
3. arquivo legado gemini_api_key.txt (só a chave do Gemini).

As credenciais encontradas são exportadas para os.environ, que é de onde o SDK do Gemini, o kagglehub e o
LangSmith as leem. Os valores nunca são impressos (só os 4 últimos caracteres).
"""
import os

CREDENCIAIS = ["GEMINI_API_KEY", "LANGSMITH_API_KEY", "LANGSMITH_PROJECT", "KAGGLE_USERNAME", "KAGGLE_KEY"]
PROJETO_LANGSMITH_PADRAO = "voice-of-customer-rag"
ENDPOINT_LANGSMITH_PADRAO = "https://api.smith.langchain.com"


def achar_raiz(inicio: str = None) -> str:
    """Sobe a partir da pasta atual até encontrar a raiz do repositório (a que contém src/voc_rag)."""
    pasta = os.path.abspath(inicio or os.getcwd())
    for _ in range(6):
        if os.path.isdir(os.path.join(pasta, "src", "voc_rag")):
            return pasta
        pai = os.path.dirname(pasta)
        if pai == pasta:
            break
        pasta = pai
    raise FileNotFoundError(f"Raiz do repositório (com src/voc_rag) não encontrada a partir de {inicio or os.getcwd()}")


def _ler_arquivo(caminho: str) -> dict:
    valores = {}
    if not os.path.exists(caminho):
        return valores
    with open(caminho, encoding="utf-8-sig") as f:
        for linha in f:
            linha = linha.strip()
            if not linha or linha.startswith("#") or "=" not in linha:
                continue
            chave, valor = linha.split("=", 1)
            valor = valor.strip().strip('"').strip("'")
            if valor and not valor.lower().startswith(("cole", "sua_", "seu_")):
                valores[chave.strip().upper()] = valor
    return valores


def _mascarar(valor: str) -> str:
    return "…" + valor[-4:] if len(valor) > 8 else "***"


def _langsmith_acessivel(endpoint: str, timeout: float = 5.0) -> bool:
    try:
        import urllib.request
        with urllib.request.urlopen(f"{endpoint.rstrip('/')}/info", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def carregar_credenciais(verbose: bool = True) -> dict:
    """Carrega as credenciais, exporta para os.environ e configura o tracing do LangSmith."""
    raiz = achar_raiz()
    arquivo = os.path.join(raiz, "credenciais.txt")
    do_arquivo = _ler_arquivo(arquivo)
    legado = os.path.join(raiz, "gemini_api_key.txt")
    if "GEMINI_API_KEY" not in do_arquivo and os.path.exists(legado):
        chave = open(legado, encoding="utf-8").read().strip()
        if chave and not chave.upper().startswith("COLE"):
            do_arquivo["GEMINI_API_KEY"] = chave

    credenciais, origem = {}, {}
    for nome in CREDENCIAIS:
        if os.environ.get(nome, "").strip():
            credenciais[nome], origem[nome] = os.environ[nome].strip(), "variável de ambiente"
        elif nome in do_arquivo:
            credenciais[nome], origem[nome] = do_arquivo[nome], "credenciais.txt"
            os.environ[nome] = do_arquivo[nome]

    # LangSmith: liga o tracing só se houver chave E o endpoint for acessível (o Free Edition restringe a saída à internet)
    langsmith = "desligado (sem LANGSMITH_API_KEY)"
    if credenciais.get("LANGSMITH_API_KEY"):
        os.environ.setdefault("LANGSMITH_PROJECT", PROJETO_LANGSMITH_PADRAO)
        os.environ.setdefault("LANGSMITH_ENDPOINT", ENDPOINT_LANGSMITH_PADRAO)
        if _langsmith_acessivel(os.environ["LANGSMITH_ENDPOINT"]):
            os.environ["LANGSMITH_TRACING"] = "true"
            langsmith = f"ligado → projeto '{os.environ['LANGSMITH_PROJECT']}'"
        else:
            os.environ["LANGSMITH_TRACING"] = "false"
            langsmith = "desligado (endpoint do LangSmith inacessível a partir deste ambiente)"
    else:
        os.environ["LANGSMITH_TRACING"] = "false"

    if verbose:
        print(f"Arquivo de credenciais: {arquivo} ({'encontrado' if os.path.exists(arquivo) else 'NÃO encontrado'})")
        for nome in ["GEMINI_API_KEY", "LANGSMITH_API_KEY", "KAGGLE_USERNAME", "KAGGLE_KEY"]:
            if nome in credenciais:
                valor = credenciais[nome] if nome == "KAGGLE_USERNAME" else _mascarar(credenciais[nome])
                print(f"  {nome:<18} ✅ {valor} ({origem[nome]})")
            else:
                print(f"  {nome:<18} — não informado")
        print(f"  LangSmith tracing: {langsmith}")
    return credenciais
