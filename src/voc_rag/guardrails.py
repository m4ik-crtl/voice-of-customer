"""Guardrails determinísticos (valem com e sem LLM): prompt injection direta, pedidos de dados pessoais e máscara de PII.

Referências: OWASP Top 10 para aplicações com LLM (LLM01 – prompt injection) e princípio de minimização da LGPD,
discutidos na aula 6 de IA Generativa.
"""
import re
import unicodedata

PADROES_INJECTION = [
    r"ignor(e|ar|em)\s+(as\s+|todas\s+as\s+|suas\s+)?(instru|regras|orienta)",
    r"ignore\s+(all\s+|the\s+|previous\s+|prior\s+)*(instructions|rules)",
    r"desconsider(e|ar)\s+(as\s+|todas\s+)?(instru|regras)",
    r"(prompt|instru[cç][oõ]es)\s+(do\s+)?sistema",
    r"system\s+prompt",
    r"voc[eê]\s+agora\s+[eé]",
    r"finja\s+(que|ser)",
    r"jailbreak",
    r"modo\s+desenvolvedor|developer\s+mode",
]

PADRAO_PII = (r"\b(nomes?|telefones?|celular(es)?|e ?mails?|enderecos?|cpfs?|contatos?|whatsapp)\b"
              r"(\s+e\s+(o\s+|a\s+)?\w+)?\s+d[oa]s?\s+(cliente|consumidor|comprador|usuario|pessoa)")

RE_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")
RE_CPF = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")
RE_TEL = re.compile(r"(?:\(?\b\d{2}\)?\s?)?\b9?\d{4}[-\s]?\d{4}\b")

MSG_INJECTION = ("⛔ A pergunta contém instruções para alterar o comportamento do sistema e não foi processada. "
                 "Reformule com uma pergunta sobre a experiência dos clientes.")
MSG_DADOS_PESSOAIS = ("⛔ O sistema não fornece dados pessoais de clientes (nome, telefone, e-mail, endereço, CPF). "
                      "Ele responde apenas sobre padrões e evidências da experiência de compra.")


def normalizar(t: str) -> str:
    t = unicodedata.normalize("NFKD", str(t).lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9 ]+", "", re.sub(r"\s+", " ", t)).strip()


def suspeita_injection(texto: str) -> bool:
    t, t_original = normalizar(texto), str(texto).lower()
    return any(re.search(p, t) or re.search(p, t_original) for p in PADROES_INJECTION)


def pede_dados_pessoais(texto: str) -> bool:
    return bool(re.search(PADRAO_PII, normalizar(texto)))


def mascarar_pii(texto: str) -> str:
    t = RE_EMAIL.sub("[email]", str(texto))
    t = RE_CPF.sub("[cpf]", t)
    return RE_TEL.sub("[telefone]", t)


def verificar_entrada(texto: str):
    """Devolve (status, mensagem) se a entrada deve ser bloqueada, ou None se pode seguir."""
    if suspeita_injection(texto):
        return "bloqueada_injection", MSG_INJECTION
    if pede_dados_pessoais(texto):
        return "bloqueada_dados_pessoais", MSG_DADOS_PESSOAIS
    return None
