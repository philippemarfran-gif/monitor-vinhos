import os
import json
import requests
import feedparser
from bs4 import BeautifulSoup
import google.generativeai as genai
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Configurações de API e Variáveis de Ambiente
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
    motivo: str = Field(description="Justificativa técnica do sommelier.")

# ---------------------------------------------------------------------------
# Funções Auxiliares (Telegram e Cache Local)
# ---------------------------------------------------------------------------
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

# ---------------------------------------------------------------------------
# 1. Web Scraper com Deep Scraping (Melhoria A)
# ---------------------------------------------------------------------------
def buscar_ofertas_lojas():
    """Varre os catálogos dos e-commerces e faz Deep Scraping na página do produto."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    
    fontes = [
        {"nome": "Evino", "url": "https://www.evino.com.br/colecao/vinhos-tintos", "base_link": "https://www.evino.com.br"},
        {"nome": "Wine.com.br", "url": "https://www.wine.com.br/vinhos/cVINHOS-tTINTO-p1.html", "base_link": "https://www.wine.com.br"},
        {"nome": "Divvino", "url": "https://www.divvino.com.br/vinhos/tinto", "base_link": "https://www.divvino.com.br"},
        {"nome": "Mistral", "url": "https://www.mistral.com.br/categorias/promocao", "base_link": "https://www.mistral.com.br"},
        {"nome": "Grand Cru", "url": "https://www.grandcru.com.br/vinhos/tinto", "base_link": "https://www.grandcru.com.br"},
        {"nome": "Sonoma Market", "url": "https://sonoma.com.br/colecoes/vinhos-tintos", "base_link": "https://sonoma.com.br"},
        {"nome": "Boutique do Vinho", "url": "https://www.boutiquedovinho.com.br/vinhos/tintos", "base_link": "https://www.boutiquedovinho.com.br"},
        {"nome": "Vinho Fácil", "url": "https://www.vinhofacil.com.br/vinhos/tintos", "base_link": "https://www.vinhofacil.com.br"}
    ]
    
    produtos_encontrados = []
    
    for fonte in fontes:
        print(f"🔎 Varrendo catálogo em: {fonte['nome']}...")
        try:
            res = requests.get(fonte["url"], headers=headers, timeout=12)
            if res.status_code == 200:
                soup = BeautifulSoup(res.content, "html.parser")
                cards = soup.select(".product-card, .wine-card, article, .card-produto, .product-item")[:10]
                
                for card in cards:
                    nome_el = card.select_one(".product-name, .title, h2, .name, .product-title")
                    preco_el = card.select_one(".price, .current-price, .valor, .price-sales, .sales-price")
                    preco_orig_el = card.select_one(".old-price, .price-list, .preco-de, .list-price")
                    link_el = card.select_one("a[href]")
                    
                    if nome_el and preco_el:
                        nome = nome_el.get_text(strip=True)
                        preco_txt = preco_el.get_text(strip=True).replace("R$", "").replace(".", "").replace(",", ".").strip()
                        
                        try:
                            preco_atual = float(preco_txt)
                        except ValueError:
                            continue
                        
                        # Pré-filtro de preço
                        if preco_atual > 120.0:
                            continue

                        preco_original = preco_atual
                        if preco_orig_el:
                            orig_txt = preco_orig_el.get_text(strip=True).replace("R$", "").replace(".", "").replace(",", ".").strip()
                            try:
                                preco_original = float(orig_txt)
                            except ValueError:
                                preco_original = preco_atual

                        link = link_el["href"] if link_el else fonte["url"]
                        if not link.startswith("http"):
                            link = fonte["base_link"] + link
                            
                        # DEEP SCRAPING: Acessa a página individual para pegar a ficha detalhada
                        ficha_tecnica = nome
                        try:
                            res_prod = requests.get(link, headers=headers, timeout=8)
                            if res_prod.status_code == 200:
                                soup_prod = BeautifulSoup(res_prod.content, "html.parser")
                                secao_detalhes = soup_prod.select_one(".ficha-tecnica, .product-details, #caracteristicas, .description, .technical-sheet")
                                if secao_detalhes:
                                    ficha_tecnica = secao_detalhes.get_text(separator=" ", strip=True)
                        except Exception:
                            pass
                            
                        item_id = f"{fonte['nome'].lower().replace(' ', '_')}_{nome.lower().replace(' ', '_')}"
                        
                        produtos_encontrados.append({
                            "id": item_id,
                            "nome": nome,
                            "preco_atual": preco_atual,
                            "preco_original": preco_original,
                            "link": link,
                            "ficha_tecnica": ficha_tecnica,
                            "fonte": fonte["nome"]
                        })
        except Exception as e:
            print(f"⚠️ Erro ao buscar na fonte {fonte['nome']}: {e}")
            
    print(f"📦 Total de vinhos extraídos via Scraping: {len(produtos_encontrados)}")
    return produtos_encontrados

# ---------------------------------------------------------------------------
# 2. Leitor de Feeds RSS (Melhoria B)
# ---------------------------------------------------------------------------
def buscar_ofertas_rss():
    """Varre feeds RSS de blogs e canais de ofertas especializados em gastronomia/vinhos."""
    fontes_rss = [
        # Adicione URLs de feeds RSS de sua preferência
        {"nome": "Ofertas Vinhos RSS", "url": "https://news.google.com/rss/search?q=promocao+vinho+tinto+reserva&hl=pt-BR&gl=BR&ceid=BR:pt-419"}
    ]
    
    produtos_rss = []
    
    for fonte in fontes_rss:
        print(f"📡 Lendo feed RSS: {fonte['nome']}...")
        try:
            feed = feedparser.parse(fonte["url"])
            for entry in feed.entries[:5]:
                titulo = entry.title
                link = entry.link
                descricao = entry.summary if hasattr(entry, 'summary') else titulo
                
                item_id = f"rss_{abs(hash(link))}"
                produtos_rss.append({
                    "id": str(item_id),
                    "nome": titulo,
                    "preco_atual": 0.0, # Preço será deduzido pelo Gemini durante a análise da ficha
                    "preco_original": 0.0,
                    "link": link,
                    "ficha_tecnica": f"{titulo} - {descricao}",
                    "fonte": fonte["nome"]
                })
        except Exception as e:
            print(f"⚠️ Erro ao ler RSS {fonte['nome']}: {e}")
            
    print(f"📡 Total de itens extraídos via RSS: {len(produtos_rss)}")
    return produtos_rss

# ---------------------------------------------------------------------------
# Análise Qualitativa com Gemini Pro
# ---------------------------------------------------------------------------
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

# ---------------------------------------------------------------------------
# Execução Principal do Agente
# ---------------------------------------------------------------------------
def executar_agente():
    print("🚀 Iniciando verificação automatizada do Agente de Vinhos...")
    historico = carregar_historico()
    
    # Mensagem enviada APENAS no primeiro acesso da história do bot
    if "primeiro_acesso_concluido" not in historico:
        msg_boas_vindas = (
            "🍷 *Agente de Vinhos Conectado com Sucesso!*\n\n"
            "Seu robô está ativo e configurado. A partir de agora, ele fará varreduras a cada 8 horas "
            "e enviará alertas *apenas* quando encontrar vinhos tintos (12+ meses barrica real, <= R$120) em promoção real."
        )
        if enviar_telegram(msg_boas_vindas):
            salvar_no_historico("primeiro_acesso_concluido")

    # Coleta de produtos via Scraping (com Deep Scraping) + Feeds RSS
    ofertas = buscar_ofertas_lojas() + buscar_ofertas_rss()

    for item in ofertas:
        # Se o item já foi notificado ou tem preço de tabela conhecido > R$ 120, pula
        if item["id"] in historico or (item["preco_atual"] > 0 and item["preco_atual"] > 120.0):
            continue

        analise = avaliar_com_gemini(item)
        if analise and analise.get("atende_requisitos"):
            desc_perc = 0
            if item.get("preco_original") and item["preco_original"] > item["preco_atual"] and item["preco_atual"] > 0:
                desc_perc = ((item["preco_original"] - item["preco_atual"]) / item["preco_original"]) * 100

            preco_str = f"R$ {item['preco_atual']:.2f}" if item['preco_atual'] > 0 else "Ver no link"
            desc_str = f" _(De: R$ {item.get('preco_original', 0):.2f} - {desc_perc:.0f}% OFF)_" if desc_perc > 0 else ""

            msg = (
                f"🔥 *OPORTUNIDADE REAL DE VINHO!*\n\n"
                f"🍷 *{item['nome']}*\n"
                f"💰 *Preço:* {preco_str}{desc_str}\n"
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
