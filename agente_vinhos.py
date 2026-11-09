import os
import json
import requests
import google.generativeai as genai
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configurações de API
# ---------------------------------------------------------------------------
GENAI_API_KEY = os.getenv("GEMINI_API_KEY")
genai.configure(api_key=GENAI_API_KEY)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")
CACHE_FILE = "vinhos_notificados.json"

class AnaliseVinhoAvancada(BaseModel):
    atende_requisitos: bool = Field(description="True se for Tinto, <= R$120, barrica real >=12 meses e promoção real.")
    meses_barrica: int = Field(description="Meses de estágio em barrica.")
    tipo_carvalho: str = Field(description="Origem/uso do carvalho.")
    desconto_relevante: bool = Field(description="True se for um achado real e não o preço comum de tabela.")
    pontuacao_ou_critica: str = Field(description="Pontuação de críticos ou 'Não informada'.")
    motivo: str = Field(description="Justificativa do sommelier.")

def enviar_telegram(texto):
    """Envia mensagem para o Telegram e exibe o resultado no log de execução."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": texto,
        "parse_mode": "Markdown",
        "disable_web_page_preview": False
    }
    try:
        response = requests.post(url, json=payload, timeout=10)
        res_data = response.json()
        if response.status_code == 200 and res_data.get("ok"):
            print("✅ Mensagem enviada com SUCESSO no Telegram!")
            return True
        else:
            print(f"❌ ERRO no envio do Telegram (Status {response.status_code}): {res_data}")
            return False
    except Exception as e:
        print(f"❌ ERRO EXCEÇÃO no envio do Telegram: {e}")
        return False

def carregar_historico():
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return []
    return []

def salvar_no_historico(vinho_id):
    historico = carregar_historico()
    if vinho_id not in historico:
        historico.append(vinho_id)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(historico, f, ensure_ascii=False, indent=2)

def avaliar_com_gemini(vinho):
    model = genai.GenerativeModel("gemini-1.5-pro")
    prompt = f"""
    Você é um sommelier técnico. Avalie se o vinho abaixo é uma OPORTUNIDADE REAL de Vinho Tinto de Guarda/Estruturado.

    CRITÉRIOS OBRIGATÓRIOS:
    1. Vinho Tinto.
    2. Preço promocional MÁXIMO de R$ 120,00.
    3. Passagem por BARRICA DE CARVALHO de NO MÍNIMO 12 MESES (Rejeitar chips, aduelas ou apenas contato com madeira).
    4. OPORTUNIDADE REAL: Rejeitar rótulos cujo preço comum de mercado já é nativamente abaixo de R$ 90 (como linhas comerciais de grande volume estilo Partridge Reserva, etc). O vinho deve ser de uma categoria superior (Reserva, Gran Reserva, Crianza respeitado) em PROMOÇÃO REAL.

    Dados do Vinho:
    - Nome: {vinho['nome']}
    - Preço Atual: R$ {vinho['preco_atual']}
    - Preço Original / De Lista: R$ {vinho.get('preco_original', 'Não informado')}
    - Ficha Técnica: {vinho['ficha_tecnica']}
    """
    try:
        res = model.generate_content(
            prompt,
            generation_config=genai.GenerationConfig(
                response_mime_type="application/json",
                response_schema=AnaliseVinhoAvancada,
                temperature=0.1
            )
        )
        return json.loads(res.text)
    except Exception as e:
        print(f"Erro na análise do Gemini: {e}")
        return None

def executar_agente():
    print("🚀 Iniciando verificação do Agente de Vinhos...")
    historico = carregar_historico()
    
    # -----------------------------------------------------------------------
    # TESTE DE PRIMEIRA UTILIZAÇÃO (Envia UMA ÚNICA VEZ e salva na memória)
    # -----------------------------------------------------------------------
    if "primeiro_acesso_concluido" not in historico:
        msg_boas_vindas = (
            "🍷 *Agente de Vinhos Conectado com Sucesso!*\n\n"
            "Seu robô está ativo e configurado. A partir de agora, ele fará varreduras a cada 8 horas "
            "e enviará alertas *apenas* quando encontrar vinhos tintos (12+ meses barrica real, <= R$120) em promoção real."
        )
        if enviar_telegram(msg_boas_vindas):
            salvar_no_historico("primeiro_acesso_concluido")

    # -----------------------------------------------------------------------
    # Ofertas para Análise
    # -----------------------------------------------------------------------
    ofertas = [
        {
            "id": "tomares_crianza_10990",
            "nome": "Marquês de Tomares Crianza DOCa Rioja",
            "preco_atual": 109.90,
            "preco_original": 169.90,
            "link": "https://www.evino.com.br/produto/marques-de-tomares-crianza-doca-rioja",
            "ficha_tecnica": "12 meses em barricas de carvalho francês e americano + 12 meses em garrafa. 91 Pts Tim Atkin.",
            "fonte": "Evino"
        }
    ]

    for item in ofertas:
        # Se já foi notificado anteriormente ou ultrapassa o valor limite, ignora
        if item["id"] in historico or item["preco_atual"] > 120.0:
            continue

        analise = avaliar_com_gemini(item)
        if analise and analise.get("atende_requisitos"):
            desc_perc = 0
            if item.get("preco_original") and item["preco_original"] > item["preco_atual"]:
                desc_perc = ((item["preco_original"] - item["preco_atual"]) / item["preco_original"]) * 100

            msg = (
                f"🔥 *OPORTUNIDADE REAL DE VINHO!*\n\n"
                f"🍷 *{item['nome']}*\n"
                f"💰 *Preço:* R$ {item['preco_atual']:.2f} _(De: R$ {item.get('preco_original', 0):.2f} - {desc_perc:.0f}% OFF)_\n"
                f"🪵 *Estágio:* {analise['meses_barrica']} meses ({analise['tipo_carvalho']})\n"
                f"⭐ *Pontuação:* {analise['pontuacao_ou_critica']}\n"
                f"🏪 *Fonte:* {item['fonte']}\n\n"
                f"📝 _Sommelier AI:_ {analise['motivo']}\n\n"
                f"🔗 [Garantir Garrafa]({item['link']})"
            )
            if enviar_telegram(msg):
                salvar_no_historico(item["id"])

if __name__ == "__main__":
    executar_agente()
