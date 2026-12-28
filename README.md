# ead_estacio_dl

> **Aviso:** este projeto (código e documentação) foi gerado/desenvolvido com assistência de IA generativa. Revise o conteúdo antes de usar ou compartilhar.

Baixa automaticamente PDFs, vídeos e podcasts de todas as disciplinas do portal do aluno da Estácio (`estudante.estacio.br`), incluindo semestres anteriores.

O script:

- Lê o token de acesso direto do perfil do Google Chrome (sem pedir senha e sem abrir navegador);
- Lista todas as disciplinas de todos os períodos aos quais a matrícula tem acesso, removendo disciplinas repetidas (mantém a oferta mais recente de cada código);
- Salva um `manifest.json` com a lista de disciplinas, temas e links (sem nome, id, matrícula ou turma), permitindo continuar os downloads mesmo depois que o token expirar;
- Baixa **uma disciplina por vez**, tema por tema, de forma sequencial;
- Ignora arquivos que já existem (pode interromper com `Ctrl+C` e rodar de novo para retomar);
- Usa arquivos `.part` temporários para não deixar arquivos incompletos em caso de falha.

## Requisitos

- Python 3.10+ (testado com Python 3.12)
- Pacote Python `requests`
- `ffmpeg` instalado e disponível no `PATH` (usado para baixar as videoaulas em HLS e remuxar para `.mp4`)
- Google Chrome com sessão ativa em <https://estudante.estacio.br> (login via Microsoft)

Instalação no Arch Linux (exemplo):

```bash
sudo pacman -S python-requests ffmpeg
# ou, em um virtualenv:
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Como usar

1. Abra o Chrome e faça login em <https://estudante.estacio.br> (o login redireciona para a Microsoft e volta para o portal). Deixe a aba aberta se quiser que o token seja renovado pelo próprio site.
2. Rode o script:

```bash
python3 main.py --list      # apenas lista as disciplinas encontradas
python3 main.py             # lista tudo e baixa tudo (padrão: ./downloads)
```

Opções úteis:

```bash
# escolher pasta de destino
python3 main.py --output ~/Estacio

# baixar apenas uma disciplina (código ou parte do nome)
python3 main.py --subject DGT0517

# baixar apenas um tema (id ou parte do título) de uma disciplina
python3 main.py --subject DGT0517 --tema 04703

# apenas mostrar as mídias encontradas, sem baixar
python3 main.py --dry-run

# forçar o uso do manifest.json salvo (não consulta o portal)
python3 main.py --use-cache

# passar um access token manualmente (útil se o Chrome for outro perfil/navegador)
python3 main.py --token "eyJ..."

# usar o MP4 processado em 1080p (mais leve/rápido) em vez do original
python3 main.py --processado
```

> O token extraído do Chrome é usado apenas para listar disciplinas/temas e montar o `manifest.json`. O conteúdo em si (PDFs, vídeos e podcasts) é baixado por APIs públicas, então os downloads continuam funcionando mesmo depois que o token expirar. Se o token expirar e não houver `manifest.json` na pasta de saída, basta fazer login novamente no Chrome e rodar o script.

## Estrutura dos downloads


- `manifest.json` guarda a lista de disciplinas/temas com os links do portal e deve ficar na raiz da pasta de downloads.
- Pastas de tema: `{ordem} - {título} ({id do tema})`.
- Arquivos: `{sequência} - {tipo} - {rótulo}.{ext}`, onde tipo é `PDF`, `Vídeo` ou `Podcast`.
- Dentro de cada tema, a numeração é separada por tipo (PDF 01, 02...; Vídeo 01, 02...; Podcast 01, 02...).
- Os arquivos de vídeo são baixados em 1080p (H.264 + AAC) e salvos como `.mp4`; por padrão tenta primeiro o arquivo original de maior bitrate. Com `--processado`, usa o MP4 processado do player (arquivo único, íntegro e mais leve/rápido).

## Observações e limitações

- **Escopo:** apenas PDFs, vídeos e podcasts. Questionários, atividades, quizzes, imagens e textos das páginas não são baixados.
- **Conteúdo Sway** (`sway.office.com`) é ignorado, pois não é um arquivo direto de PDF/vídeo/podcast.
- **Vídeos incorporados do YouTube/Vimeo** em algumas páginas antigas são apenas avisados (não são baixados; seria necessário `yt-dlp`).
- Alguns temas antigos têm vídeos tanto na página antiga (`stecine.azureedge.net`) quanto no tema migrado (API Scientia). O script coleta os dois e remove duplicatas pelo token/URL do vídeo.
- Tokens de vídeo do player Yduqs são resolvidos pela API pública do player; se um vídeo estiver protegido por DRM, ele é reportado como erro e os demais continuam.
- Para vídeos do player Yduqs, o script usa a API de download do player: por padrão tenta o arquivo original (`isAlta=S`, maior bitrate, hospedado no Azure Blob — pode ser mais lento dependendo da rede) e, se indisponível, o MP4 processado em 1080p (`isAlta=N`, o mesmo do botão de download do player, arquivo único e sem os truncamentos do HLS). Com `--processado`, vai direto para o processado. Se ambos falharem, usa o HLS como fallback. Arquivos originais em `.mov` são remuxados para `.mp4` sem recodificar.
- No fallback HLS, alguns segmentos do CDN podem vir truncados/corrompidos; o `ffmpeg` descarta os pacotes com erro e continua o download do restante do vídeo.
- O resumo final mostra quantos arquivos foram baixados, quantos já existiam e eventuais falhas. O script retorna código 0 se tudo ocorreu bem, 1 se houve algum erro de download e 2 para erro de autenticação/ambiente.
