"""Cliente Gemini com rotação de modelos, retry e controle de ritmo.

Tratamento de erros:
- 503 (sobrecarga), 500, 504 e timeout -> passa para o próximo modelo e coloca o que falhou em cooldown
  (as próximas chamadas não perdem tempo com ele).
- 429 (cota por minuto) -> respeita o tempo de espera informado pela API (RetryInfo); se for curto, espera e
  tenta de novo no mesmo modelo; se for longo, troca de modelo.
- 404 (modelo indisponível para a chave) e 400 (configuração não suportada) -> troca de modelo.
- 401/403 (chave inválida) -> interrompe: trocar de modelo não resolveria.
- JSON inválido na resposta -> troca de modelo.
- Se nenhum modelo responder numa rodada, espera e faz nova rodada (até `rodadas`), ignorando os cooldowns.
- `intervalo_min_s` espaça chamadas ao mesmo modelo (ex.: 4,2 s para o limite gratuito de 15 requisições/minuto).
Todas as tentativas são devolvidas em "historico" para o log de observabilidade.
"""
import json
import random
import re
import time

from google import genai
from google.genai import errors, types

from .observabilidade import traceable


class TodosModelosFalharam(RuntimeError):
    def __init__(self, historico):
        super().__init__("Nenhum modelo da rotação respondeu.")
        self.historico = historico


def _atraso_sugerido(erro) -> float:
    """Lê o tempo de espera sugerido pela API (RetryInfo.retryDelay ou 'retry in Xs')."""
    try:
        detalhes = erro.details.get("error", erro.details) if isinstance(erro.details, dict) else {}
        for d in detalhes.get("details", []) or []:
            if "retryDelay" in d:
                return float(str(d["retryDelay"]).rstrip("s"))
    except Exception:
        pass
    m = re.search(r"retry in ([\d.]+)\s*s", str(erro), re.I)
    return float(m.group(1)) if m else 0.0


class GeminiRotativo:
    def __init__(self, api_key, modelos, timeout_s=30, tentativas_429=3, cooldown_s=120,
                 rodadas=3, espera_max_s=60, intervalo_min_s=0.0):
        self.client = genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=timeout_s * 1000))
        self.modelos = list(modelos)
        self.tentativas_429 = tentativas_429
        self.cooldown_s = cooldown_s
        self.rodadas = rodadas
        self.espera_max_s = espera_max_s
        self.intervalo_min_s = intervalo_min_s
        self.bloqueado_ate = {}
        self.ultima_chamada = {}
        self.chave_invalida = None   # preenchido se a API recusar a chave (401/403): o pipeline cai no modo extrativo

    def _respeitar_intervalo(self, modelo):
        if self.intervalo_min_s > 0:
            falta = self.ultima_chamada.get(modelo, 0) + self.intervalo_min_s - time.time()
            if falta > 0:
                time.sleep(falta)
        self.ultima_chamada[modelo] = time.time()

    @traceable(run_type="llm", name="gemini_rotativo", metadata={"ls_provider": "google_genai"})
    def gerar_json(self, prompt: str, system: str, schema, temperature: float = 0.1) -> dict:
        historico = []
        if self.chave_invalida:
            raise TodosModelosFalharam([{"status": "chave_invalida", "motivo": self.chave_invalida}])
        config = types.GenerateContentConfig(
            system_instruction=system,
            temperature=temperature,
            response_mime_type="application/json",
            response_schema=schema,
        )
        for rodada in range(1, self.rodadas + 1):
            for modelo in self.modelos:
                if rodada == 1 and time.time() < self.bloqueado_ate.get(modelo, 0):
                    historico.append({"modelo": modelo, "status": "pulado_cooldown", "rodada": rodada})
                    continue
                for tentativa in range(1, self.tentativas_429 + 1):
                    self._respeitar_intervalo(modelo)
                    t0 = time.time()
                    try:
                        r = self.client.models.generate_content(model=modelo, contents=prompt, config=config)
                        dados = json.loads(r.text)
                        u = r.usage_metadata
                        historico.append({"modelo": modelo, "status": "ok", "ms": int((time.time() - t0) * 1000), "rodada": rodada})
                        self.bloqueado_ate.pop(modelo, None)
                        t_in = int(getattr(u, "prompt_token_count", 0) or 0)
                        t_out = int(getattr(u, "candidates_token_count", 0) or 0)
                        return {
                            "dados": dados,
                            "modelo": modelo,
                            "tokens_entrada": t_in,
                            "tokens_saida": t_out,
                            "historico": historico,
                            # formato reconhecido pelo LangSmith para contabilizar tokens
                            "usage_metadata": {"input_tokens": t_in, "output_tokens": t_out, "total_tokens": t_in + t_out},
                            "ls_model_name": modelo,
                        }
                    except errors.APIError as e:
                        codigo = getattr(e, "code", None)
                        historico.append({"modelo": modelo, "status": f"erro_{codigo}", "ms": int((time.time() - t0) * 1000), "rodada": rodada})
                        if codigo in (401, 403):
                            # chave inválida, revogada ou vazada: trocar de modelo não resolve
                            self.chave_invalida = str(getattr(e, "message", "") or e)[:200]
                            print(f"⛔ A API do Gemini recusou a chave ({codigo}): {self.chave_invalida}\n"
                                  "   Gere uma nova em https://aistudio.google.com/apikey e atualize o credenciais.txt. "
                                  "Até lá, o pipeline segue em modo extrativo.")
                            raise TodosModelosFalharam(historico)
                        if codigo == 429:
                            atraso = _atraso_sugerido(e) or 2 ** (tentativa + 1)
                            if atraso <= self.espera_max_s and tentativa < self.tentativas_429:
                                time.sleep(atraso + random.uniform(0.5, 1.5))
                                continue
                            self.bloqueado_ate[modelo] = time.time() + atraso
                        elif codigo in (500, 503, 504):
                            self.bloqueado_ate[modelo] = time.time() + self.cooldown_s
                        elif codigo == 404:
                            self.bloqueado_ate[modelo] = time.time() + 3600
                        break
                    except json.JSONDecodeError:
                        historico.append({"modelo": modelo, "status": "json_invalido", "ms": int((time.time() - t0) * 1000), "rodada": rodada})
                        break
                    except Exception as e:  # timeout de rede e afins
                        historico.append({"modelo": modelo, "status": f"falha_{type(e).__name__}", "ms": int((time.time() - t0) * 1000), "rodada": rodada})
                        self.bloqueado_ate[modelo] = time.time() + self.cooldown_s
                        break
            if rodada < self.rodadas:
                espera = min(self.espera_max_s, 5 * 2 ** (rodada - 1)) + random.uniform(0, 1)
                historico.append({"status": "aguardando_nova_rodada", "s": round(espera, 1), "rodada": rodada})
                time.sleep(espera)
        raise TodosModelosFalharam(historico)
