"""Interface de conversa no notebook (ipywidgets, suportado no Databricks Runtime 13+ e no serverless).

- `criar_chat(agente, sugestoes)` monta a interface: histórico em bolhas, caixa de pergunta, botões de sugestão,
  rastro do agente (ferramentas chamadas) e evidências recuperadas.
- `render_turno(turno)` devolve o HTML de uma troca (usado também pela alternativa sem ipywidgets: displayHTML).
Tema claro e forçado (cores explícitas), legível mesmo com o notebook em modo escuro.
"""
import html
import re

try:
    import markdown as _md
except ImportError:
    _md = None

CSS = """
<style>
.voc-wrap{font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;background:#f6f7fb;color:#1f2430;
  border:1px solid #e3e6ee;border-radius:14px;padding:16px;max-width:1100px}
.voc-head{display:flex;align-items:center;gap:10px;margin-bottom:10px}
.voc-head h2{margin:0;font-size:20px;color:#1f2430}.voc-head span{color:#5b6475;font-size:13px}
.voc-user{background:#2f5bea;color:#fff;border-radius:14px 14px 4px 14px;padding:10px 14px;margin:14px 0 6px auto;
  max-width:75%;width:fit-content;font-size:14.5px}
.voc-bot{background:#fff;border:1px solid #e3e6ee;border-radius:14px 14px 14px 4px;padding:14px 18px;margin:6px 0 4px 0;
  max-width:95%;font-size:14.5px;line-height:1.55;color:#1f2430}
.voc-bot h3,.voc-bot h4{font-size:15.5px;margin:12px 0 4px;color:#1a3fb8}
.voc-bot table{border-collapse:collapse;font-size:13px;margin:8px 0}.voc-bot td,.voc-bot th{border:1px solid #e3e6ee;padding:4px 8px}
.voc-bot th{background:#eef2ff}
.voc-meta{font-size:12px;color:#6b7384;margin:2px 0 6px 4px}
.voc-badge{display:inline-block;border-radius:999px;padding:1px 9px;font-size:11.5px;font-weight:600;margin-right:6px}
.voc-ok{background:#e3f6ea;color:#17703c}.voc-warn{background:#fff3dc;color:#8a5a00}.voc-block{background:#fde7e7;color:#a42020}
.voc-steps{font-size:12.5px;color:#3b4252;background:#f4f6fb;border-radius:10px;padding:8px 12px;margin-top:8px}
.voc-steps summary,.voc-ev summary{cursor:pointer;color:#2f5bea;font-weight:600}
.voc-ev table{border-collapse:collapse;font-size:12px;width:100%}.voc-ev td,.voc-ev th{border-bottom:1px solid #e3e6ee;padding:4px 6px;text-align:left;vertical-align:top}
.voc-cite{background:#eef2ff;color:#1a3fb8;border-radius:5px;padding:0 4px;font-size:12px;white-space:nowrap}
.voc-empty{color:#6b7384;font-size:14px;padding:6px 2px}
</style>
"""

ICONES = {"buscar_avaliacoes": "🔎", "consultar_indicadores": "📊", "contar_mencoes": "🔢",
          "responder_com_busca": "✅", "responder": "✍️", "recusar": "⛔"}
STATUS_CLASSE = {"respondida": ("voc-ok", "respondida"), "respondida_extrativa": ("voc-ok", "respondida (extrativa)"),
                 "sem_evidencia_suficiente": ("voc-warn", "sem evidência suficiente"),
                 "fora_de_escopo": ("voc-warn", "fora do escopo"), "recusada_pelo_agente": ("voc-warn", "recusada"),
                 "bloqueada_injection": ("voc-block", "bloqueada: injection"),
                 "bloqueada_dados_pessoais": ("voc-block", "bloqueada: dados pessoais")}


def md_para_html(texto: str) -> str:
    if _md is not None:
        h = _md.markdown(texto, extensions=["tables"])
    else:
        h = "<p>" + html.escape(texto).replace("\n\n", "</p><p>").replace("\n", "<br>") + "</p>"
    return re.sub(r"\[([0-9a-f]{32})\s*\|\s*(Nota\s*\d/5)\]",
                  lambda m: f'<span class="voc-cite" title="review_id {m.group(1)}">{m.group(1)[:8]}… · {m.group(2)}</span>', h)


def render_turno(t: dict) -> str:
    classe, rotulo = STATUS_CLASSE.get(t.get("status"), ("voc-warn", t.get("status", "")))
    partes = [f'<div class="voc-user">{html.escape(t["pergunta"])}</div>',
              f'<div class="voc-bot">{md_para_html(t.get("resposta", ""))}']
    if t.get("passos"):
        itens = ""
        for p in t["passos"]:
            resumo = f'<br><span style="color:#6b7384">{html.escape(str(p["resumo"]))}</span>' if p.get("resumo") else ""
            tempo = f' <span style="color:#9aa1ad">({round(p["ms"] / 1000, 1)} s)</span>' if p.get("ms") else ""
            itens += (f"<li>{ICONES.get(p['acao'], '•')} <b>{p['acao']}</b> — "
                      f"{html.escape(str(p.get('raciocinio', '')))}{resumo}{tempo}</li>")
        partes.append(f'<details class="voc-steps"><summary>Como o agente chegou à resposta ({len(t["passos"])} passo{"s" if len(t["passos"]) != 1 else ""})</summary><ol>{itens}</ol></details>')
    ev = t.get("evidencias")
    if ev is not None and len(ev):
        linhas = "".join(
            f"<tr><td>{html.escape(str(r['review_id'])[:8])}…</td><td>{r['nota']}/5</td><td>{html.escape(str(r['categoria']))}</td>"
            f"<td>{html.escape(str(r['status_entrega']))}</td><td>{'' if r.get('score_rerank') is None else round(r['score_rerank'], 2)}</td>"
            f"<td>{html.escape(str(r['comentario'])[:220])}</td></tr>" for _, r in ev.head(12).iterrows())
        partes.append(f'<details class="voc-ev"><summary>Evidências recuperadas ({len(ev)})</summary><table><tr><th>review</th>'
                      f'<th>nota</th><th>categoria</th><th>entrega</th><th>re-rank</th><th>comentário</th></tr>{linhas}</table></details>')
    partes.append("</div>")
    modelos = ", ".join(sorted(set(t.get("modelos", [])))) or "sem LLM"
    partes.append(f'<div class="voc-meta"><span class="voc-badge {classe}">{rotulo}</span>{round(t.get("latencia_ms", 0) / 1000, 1)} s · '
                  f'modelo: {modelos} · sessão {t.get("sessao_id", "")} · turno {t.get("turno", "")}</div>')
    return "".join(partes)


def render_conversa(turnos: list, subtitulo: str = "") -> str:
    corpo = "".join(render_turno(t) for t in turnos) or \
        '<div class="voc-empty">Faça uma pergunta sobre a experiência dos clientes ou clique numa sugestão abaixo.</div>'
    return (f'{CSS}<div class="voc-wrap"><div class="voc-head"><h2>💬 Analista VoC</h2><span>{html.escape(subtitulo)}</span></div>'
            f'{corpo}</div>')


def criar_chat(agente, sugestoes: list, subtitulo: str = ""):
    import ipywidgets as w
    from IPython.display import display

    turnos = []
    tela = w.HTML(render_conversa(turnos, subtitulo))
    entrada = w.Text(placeholder="Pergunte algo sobre as avaliações dos clientes…", layout=w.Layout(width="70%"))
    enviar_btn = w.Button(description="Perguntar", button_style="primary", icon="paper-plane", layout=w.Layout(width="130px"))
    limpar_btn = w.Button(description="Nova conversa", icon="refresh", layout=w.Layout(width="150px"))
    status = w.HTML("")
    chips = [w.Button(description=s if len(s) <= 58 else s[:56] + "…", tooltip=s,
                      layout=w.Layout(width="auto", margin="2px")) for s in sugestoes]

    def bloquear(sim: bool):
        for b in [enviar_btn, limpar_btn, *chips]:
            b.disabled = sim
        entrada.disabled = sim

    def perguntar(texto: str):
        texto = (texto or "").strip()
        if not texto:
            return
        bloquear(True)
        entrada.value = ""
        status.value = f'<span style="color:#2f5bea">⏳ Analisando: <i>{html.escape(texto)}</i> (busca, re-ranking e geração podem levar alguns segundos)…</span>'
        try:
            turnos.append(agente.perguntar(texto))
        except Exception as e:  # nunca derruba a interface
            turnos.append({"pergunta": texto, "resposta": f"Erro inesperado: {type(e).__name__}: {e}", "status": "erro"})
        tela.value = render_conversa(turnos, subtitulo)
        status.value = ""
        bloquear(False)

    enviar_btn.on_click(lambda _: perguntar(entrada.value))
    try:
        entrada.on_submit(lambda _: perguntar(entrada.value))
    except Exception:
        pass
    for chip, s in zip(chips, sugestoes):
        chip.on_click(lambda _, s=s: perguntar(s))

    def nova(_):
        agente.nova_conversa()
        turnos.clear()
        tela.value = render_conversa(turnos, subtitulo)

    limpar_btn.on_click(nova)
    display(w.VBox([tela, w.HBox([entrada, enviar_btn, limpar_btn]), status,
                    w.HTML('<span style="font-size:12px;color:#6b7384">Sugestões:</span>'), w.HBox(chips, layout=w.Layout(flex_flow="row wrap"))]))
    return turnos
