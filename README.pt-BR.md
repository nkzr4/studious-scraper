# Studious Scraper

[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Licença: MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-green.svg)](LICENSE)
[![Playwright](https://img.shields.io/badge/browser-Playwright-2EAD33)](https://playwright.dev/python/)
[![Whisper](https://img.shields.io/badge/transcri%C3%A7%C3%A3o-Whisper%20GPU%2FCPU-orange)](https://github.com/ggerganov/whisper.cpp)

> **🇺🇸 [Read in English](README.md)**

**Studious Scraper** é uma CLI orientada a protocolos e um framework extensível de adaptadores que transforma cursos online, portais educacionais e hubs de documentação autorizados em uma **base de conhecimento local em Markdown** limpa, estruturada e retomável — com notas das aulas, transcrições de vídeos (legendas nativas, painéis incorporados ou transcrição local via Whisper GPU/CPU) e texto extraído de anexos PDF/PPTX/DOCX.

---

## Arquitetura

Em vez de manter scripts acoplados a sites específicos, o Studious Scraper separa **adaptadores de protocolo** dos **pipelines compartilhados de extração, mídia e persistência**, configurados via perfis declarativos em TOML (ou subclasses Python de `SourceAdapter`):

```mermaid
flowchart LR
    P["Perfil TOML / CLI"] --> A["Auth & Chromium Persistente"]
    A --> D["SourceAdapter<br/>(rest-api | spa-hls | generic-dom)"]
    D --> C["HTML da Aula -> Markdown"]
    D --> M["Pipeline de Mídia<br/>(HLS WebVTT / Embed / ffmpeg / Whisper)"]
    D --> F["Pipeline de Anexos<br/>(HTTP / Clique UI -> PDF, PPTX, DOCX)"]
    C --> O["manifest.json atômico + index.md + modules/"]
    M --> O
    F --> O
```

---

## Especificações Técnicas & Casos de Uso Suportados

| Arquétipo de Fonte / Especificação Técnica | Prontidão | Adaptador | Mecanismos Utilizados |
| --- | --- | --- | --- |
| **LMS REST Paginado via Cookie / SSO** (portais multi-curso com paginação RFC 5988 `Link: rel="next"` e prefixos XSSI opcionais) | **Imediato** (perfil TOML) | `rest-api` | Probe de autenticação, descoberta via API com fallback DOM, anexos HTTP, players incorporados e transcrições do YouTube |
| **SPA com Bearer Token + Streaming HLS** (áreas de membros modernas com headers JWT/Bearer dinâmicos e vídeo `.m3u8`) | **Imediato** (perfil TOML) | `spa-hls` | Captura automática de Bearer em requisições XHR + refresh em `401`, download paralelo de legendas WebVTT, remux AES-128 via `ffmpeg` + validação `ffprobe` |
| **Portais Estáticos / SSR e Hubs de Documentação** (wikis, ementas ou tutoriais sem APIs JSON) | **Imediato** (perfil TOML) | `generic-dom` | Descoberta de módulos/aulas por seletores CSS, limpeza HTML, coleta de links de documentos e detecção de vídeos incorporados |
| **Aulas com Múltiplos Vídeos / YouTube / `<video>`** (iframes lazy-loaded ou streams MP4 diretos) | **Imediato** | `rest-api` / `generic-dom` | Espera inteligente multi-frame, extração do painel de transcrição do YouTube, sniffer MP4 + fallback local com Whisper e intervenção manual opcional |
| **Arquivos Locais de Vídeo / Áudio Avulsos** (aulas gravadas, palestras, podcasts) | **Imediato** | Comando `transcribe` | Extração de áudio WAV 16 kHz mono via `ffmpeg` + `whisper.cpp` (GPU Vulkan/HIP/CUDA) com fallback `faster-whisper` em CPU (`int8`) |
| **Portais GraphQL / RPC Customizado / Fluxos Não-Padrão** | **Facilmente Adaptável** (~50–100 linhas) | `SourceAdapter` customizado | Subclasse de `SourceAdapter` registrada via `register_adapter()` — reaproveita auth, Whisper, WebVTT, extração de anexos e manifesto atômico |

---

## Principais Recursos

- **Inspetor Diagnóstico Universal (`inspect`)**: Aponte para qualquer URL para capturar snapshots de DOM, estado embutido (`__NEXT_DATA__`, `__NUXT__`), formatos de APIs JSON, manifests `.m3u8`/`.mpd`/`.vtt`, flags de DRM e controles do player — com **redação automática** de JWTs, tokens Bearer, cookies e parâmetros assinados de URL antes de salvar relatórios.
- **Pipeline de Transcrição em Cascata**:
  1. Legendas nativas WebVTT em HLS (download paralelo de segmentos + deduplicação de cues) ou download direto no menu do player.
  2. Extração nativa do painel de transcrição do YouTube (com suporte opcional a sessão Google/YouTube isolada via `login-youtube`).
  3. Transcrição local automática com **Whisper** (`whisper.cpp` em GPU quando `whisper-cli` está no `PATH`, com fallback automático para `faster-whisper` CPU `int8` + filtro VAD).
  4. Fila de intervenção manual assistida (abre o Chromium visível apenas para os itens em que a extração automática falhar).
- **Extração de Texto de Anexos**: Converte automaticamente `.pdf`, `.pptx` (incluindo tabelas e notas do apresentador), `.docx`, `.txt`, `.csv` e `.md` em arquivos `<nome>.extracted.md` prontos para busca e síntese.
- **Persistência Atômica e Retomável**: Registra cada item no `manifest.json` com gravação atômica via arquivo temporário e valida arquivos em disco antes de pular itens concluídos.
- **Padrão Leve Focado em Markdown**: Descarta `.mp4` temporários após a transcrição por padrão, mantendo apenas Markdown (use `--keep-videos` ou `keep_videos = true` para preservá-los).

---

## Requisitos & Instalação

- **Python** `3.12` ou `3.13` (gerenciado com [`uv`](https://docs.astral.sh/uv/))
- **`ffmpeg`** e **`ffprobe`** no `PATH` (para remux de HLS e extração de áudio)
- **Aceleração em GPU (opcional)**: [`whisper.cpp`](https://github.com/ggerganov/whisper.cpp) (`whisper-cli` com suporte Vulkan, HIP/ROCm ou CUDA) para transcrição local em alta velocidade; caso ausente, o `faster-whisper` executa automaticamente em CPU.

```bash
git clone https://github.com/nkzr4/studious-scraper.git
cd studious-scraper

uv sync
uv run playwright install chromium
```

---

## Uso Rápido

### 1. Inspecionar um portal e criar um perfil
```bash
# Inspeciona qualquer URL autorizada (salva relatório redigido em debug/inspect_report.json)
uv run studious-scraper inspect "https://portal.example.com/course" --headed

# Gera um perfil TOML inicial com base no adaptador recomendado
uv run studious-scraper init-profile spa-hls -o meu-curso.toml
```
Consulte [`examples/profiles/`](examples/profiles/) e [`docs/ADAPTERS.md`](docs/ADAPTERS.md) para exemplos completos e referência de mapeamento.

### 2. Autenticar e listar a estrutura
```bash
# Abre o Chromium visível para login interativo (compatível com SSO, MFA e CAPTCHA)
uv run studious-scraper login -p meu-curso.toml

# Opcional: conecta uma conta YouTube para vídeos incorporados restritos
uv run studious-scraper login-youtube

# Lista cursos disponíveis (multi-curso) ou módulos e aulas
uv run studious-scraper list -p meu-curso.toml
```

### 3. Extrair o conteúdo
```bash
# Extrai o curso completo (Markdown + transcrições + anexos extraídos)
uv run studious-scraper scrape -p meu-curso.toml

# Alvo em fonte multi-curso + manter vídeos MP4 + módulo específico
uv run studious-scraper scrape -p meu-curso.toml --target 01 --module 2 --keep-videos

# Forçar transcrição local com Whisper definindo o idioma
uv run studious-scraper scrape -p meu-curso.toml --prefer-whisper --whisper-language pt
```

### 4. Transcrição avulsa & verificação de status
```bash
# Transcreve um vídeo ou áudio local diretamente para Markdown
uv run studious-scraper transcribe aula.mp4 --language pt

# Verifica completude dos cursos extraídos
uv run studious-scraper status
```

---

## Estrutura de Saída Gerada

```text
output/
└── <course-slug>/
    ├── index.md                              # Índice navegável com links para todos os ativos
    ├── manifest.json                         # Estado atômico e retomável da extração
    ├── modules/
    │   └── 01-module-slug/
    │       ├── 01-lesson-slug.md             # Conteúdo da aula em Markdown + frontmatter YAML
    │       ├── 01-lesson-slug.transcript.md  # Transcrição via legenda ou Whisper
    │       ├── videos/                       # Gerado apenas quando --keep-videos está ativo
    │       │   └── 01-lesson-slug.mp4
    │       └── attachments/
    │           ├── slides.pdf
    │           └── slides.extracted.md       # Texto extraído para busca e síntese
    └── notes/
        └── .gitkeep                          # Espaço reservado para resumos e anotações de estudo
```

---

## Integração com Agentes de IA

O repositório inclui uma skill agnóstica de plataforma em [`.agents/skills/studious-scraper/SKILL.md`](.agents/skills/studious-scraper/SKILL.md), permitindo que assistentes de código inspecionem portais, gerem perfis TOML, executem extrações e validem o `manifest.json` de forma estruturada.

---

## Aviso de Uso Ético e Legal

O Studious Scraper destina-se exclusivamente ao **estudo pessoal, acessibilidade e arquivamento offline de conteúdos aos quais você possui acesso legal e autorizado**.

- A ferramenta **não** burla DRM (como Widevine/PlayReady), controles de autenticação, MFA ou CAPTCHAs — todo login ou desafio humano ocorre de forma interativa em uma janela padrão do navegador.
- Provas e questionários avaliativos são ignorados por padrão.
- O usuário é integralmente responsável por respeitar os Termos de Uso e direitos autorais de cada fonte acessada.

---

## Licença

Distribuído sob a [Licença MIT](LICENSE).
