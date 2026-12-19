# MCP para medir CDR, PNG e PDF sem abrir o CorelDRAW

Meça arquivos de impressão enviados pelos seus clientes direto no atendimento. O agente de IA recebe a largura e a altura em metros e pode exibir uma prévia com as medidas marcadas, sem precisar abrir o arquivo em um editor.

<p align="center">
  <img src="docs/img/previa-png-dtf.jpg" alt="Prévia de uma folha DTF com seis estampas, 0,84 m de largura e 0,56 m de altura" width="900">
</p>

<p align="center"><sub>Prévia gerada pelo MCP a partir de um PNG transparente, com fundo branco e réguas em metros.</sub></p>

## Do arquivo à fila de produção

Em uma estamparia DTF, confecção ou gráfica, o cliente pode enviar a arte pelo WhatsApp e receber um orçamento na mesma conversa. Para uma folha DTF já montada, por exemplo, o agente confere se a largura cabe no rolo e usa o comprimento com a tabela de preços da empresa.

```mermaid
flowchart LR
    A["Cliente envia a arte"] --> B["MCP mede e gera a prévia"]
    B --> C["Agente calcula o orçamento"]
    C --> D["Cliente paga"]
    D --> E["Pagamento confirmado"]
    E --> F["Pedido entra na fila"]
```

O MCP entrega as medidas e a prévia. O agente usa as regras comerciais da empresa para montar o orçamento. O recebimento do pagamento e a entrada na fila acontecem pelas integrações do seu atendimento.

## Automatize seu atendimento com o Joota

**O Joota ajuda estamparias DTF, confecções e gráficas a automatizar o atendimento.** Use seus agentes de IA para receber artes, coletar os dados do pedido e responder aos clientes. Com a medição deste MCP e as integrações de cobrança e produção, você pode conduzir o pedido do orçamento até a fila de impressão.

[Conheça o Joota](https://joota.app) · [Fale com Leonardo Teixeira no LinkedIn](https://www.linkedin.com/in/leonardoteixeirabr/)

## O que a ferramenta mede

| Formato | Dimensão devolvida |
| --- | --- |
| **CDR** | Tamanho do desenho inteiro de cada página, incluindo objetos posicionados fora da página do Corel. O LibreOffice Draw abre o arquivo, ajusta a página à caixa de todos os objetos e gera a prévia. A página original do documento também é devolvida como referência (`pagina_documento_largura_m` e `pagina_documento_altura_m`). |
| **PNG** | Tamanho do canvas inteiro, incluindo as margens transparentes. A escala vem do bloco `pHYs`. Se o arquivo vier sem escala física, o agente recebe as medidas em pixels e pode pedir ao cliente o tamanho final. |
| **PDF** | Tamanho de cada página visível, respeitando a área de recorte, a rotação e a unidade da página. |

As réguas marcam o canvas, a página ou, no CDR, o desenho inteiro. Se o cliente enviar várias artes soltas, o comprimento de rolo também depende da quantidade, do espaçamento e de como as artes serão distribuídas. Se um CDR não abrir corretamente, peça um PDF exportado em escala 1:1.

<details>
<summary>Ver exemplo de uma página de PDF</summary>

<p align="center">
  <img src="docs/img/previa-pdf-grafica.jpg" alt="Prévia de uma prova gráfica em PDF, 0,42 m de largura e 0,297 m de altura" width="760">
</p>

</details>

## Subir no EasyPanel

1. Crie um serviço **App**. Em **Source**, escolha **GitHub**, selecione `leonardosantost/MCP-CDR-Image-Size-Without-Corel` e use a raiz do repositório.
2. Em **Build**, escolha **Dockerfile**. A imagem já inclui o LibreOffice Draw sem interface gráfica.
3. Em **Environment**, defina as variáveis abaixo. Gere o token com `openssl rand -hex 32`.
4. Em **Domains**, aponte um domínio HTTPS para a porta interna **8000**. Faça o deploy e confira `GET /healthz`.

```dotenv
MCP_TOKEN=COLOQUE_O_TOKEN_GERADO_AQUI
ANEXO_HOSTS=chat.seudominio.com,arquivos.seudominio.com
```

`ANEXO_HOSTS` é necessário para medir por URL. Use os domínios exatos que servem os anexos originais. Se a URL do Chatwoot redirecionar para um armazenamento externo, cadastre também o domínio de destino. Os links precisam ser HTTPS na porta 443 e estar acessíveis ao serviço. Links assinados funcionam durante sua validade.

## Conectar o agente

| Configuração | Valor |
| --- | --- |
| Transporte | Streamable HTTP |
| Endpoint | `https://dtf.seudominio.com/mcp` |
| Cabeçalho | `Authorization: Bearer <MCP_TOKEN>` |
| Tempo de espera do cliente | 120 segundos |
| Ferramenta | `medir_arquivo` |

Passe a URL original do anexo. No Chatwoot, use o campo `data_url`. A prévia vem ativada e mostra a primeira página por padrão. Para selecionar outra, use `pagina_previa`.

```json
{
  "url": "https://chat.seudominio.com/rails/active_storage/blobs/redirect/.../arte.cdr",
  "incluir_previa": true,
  "pagina_previa": 1
}
```

As dimensões aparecem no conteúdo estruturado do MCP e em um bloco de texto. A imagem vem em um bloco MCP `image/jpeg`. Para enviá-la ao cliente, seu agente pode encaminhar o JPEG como anexo.

```json
{
  "formato": "CDR",
  "referencia": "pagina_nativa_cdr",
  "paginas": [{"pagina": 1, "largura_m": 0.56, "altura_m": 1.2}],
  "pagina_previa": 1
}
```

O serviço processa arquivos de até 50 MiB e 200 páginas, com até duas chamadas simultâneas por instância. O limite para prévia de PNG é de 100 megapixels. Se a renderização falhar, o serviço devolve as medidas que conseguiu ler e informa o motivo em `aviso_previa`.

## Enviar o arquivo direto pelo Joota

Cadastre no agente o servidor MCP com o nome `medir_dtf`, a URL terminada em `/mcp` e o token. No Joota com suporte a envio direto, a ferramenta `medir_anexo_dtf` recebe o `file_id` devolvido por `view_attachment`. O Joota recupera o original da conta e envia os bytes para o serviço usando o mesmo token. A prévia volta com um `previa_file_id`, que o agente pode encaminhar com `send_file`. Esse caminho funciona sem `ANEXO_HOSTS`.

Integrações próprias também podem usar `POST /measure` com `Authorization: Bearer <MCP_TOKEN>`, `Content-Type: application/octet-stream` e o arquivo no corpo da requisição. Os parâmetros de consulta `incluir_previa` e `pagina_previa` têm os mesmos padrões de `medir_arquivo`. A resposta JSON traz `structuredContent` e, se solicitada e disponível, a imagem JPEG em `content`.

## Testar com um arquivo local

Com o [uv](https://docs.astral.sh/uv/getting-started/installation/) instalado, rode na raiz do repositório. Para abrir um CDR em desenvolvimento, instale também o LibreOffice Draw. No macOS, rode `export SOFFICE_PATH=/Applications/LibreOffice.app/Contents/MacOS/soffice` se o executável estiver fora do `PATH`.

```sh
uv sync --locked --no-install-project

arquivo="$HOME/Downloads/minha-arte.cdr"
teste=$(mktemp -d)
cp "$arquivo" "$teste/attachment"
uv run --no-sync python -m dtf_mcp.measure "$teste/attachment" 1 1

cat "$teste/result.json"
# macOS
open "$teste/preview.jpg"
```

O primeiro `1` seleciona a página da prévia. O segundo `1` ativa o JPEG. Você pode usar o mesmo comando com PNG e PDF.

```sh
uv run --no-sync python -m unittest discover -s tests -v
```
