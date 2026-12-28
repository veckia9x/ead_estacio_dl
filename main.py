#!/usr/bin/env python3
"""Downloader de PDFs, vídeos e podcasts do portal do aluno Estácio.

O script usa a sessão já autenticada do Chrome (login via Microsoft em
https://estudante.estacio.br), lista todas as disciplinas de todos os
períodos, baixa uma disciplina por vez e retoma de onde parou (arquivos
já existentes são ignorados).

Uso:
    python3 main.py --list
    python3 main.py
    python3 main.py --subject DGT0517
    python3 main.py --output /caminho/downloads

Dependências externas: Python 3.9+, pacote `requests` e `ffmpeg` no PATH.
"""

from __future__ import annotations

import argparse
import base64
import html as html_lib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import quote, unquote, urljoin, urlparse

import requests


# ---------------------------------------------------------------------------
# Constantes da API do portal / player
# ---------------------------------------------------------------------------

API_BASE = "https://apis.estudante.estacio.br/rest"
PORTAL_BASE = "https://estudante.estacio.br"
SCIENTIA_API = "https://scientia.ensineme.com.br/api"
VIDEOLIB_PLAYER_API = "https://videolib.azure-api.net/videolib-estacio/v1/player"
VIDEOLIB_DOWNLOAD_API = "https://videolib.azure-api.net/videolib-estacio/v1/download"
VIDEOLIB_SUBSCRIPTION_KEY = "948e9a3be0fa4d98b846b26bd52f328a"
MSAL_AUDIENCE = "6dc3a6ce-21c9-48c2-887e-36db0bd7fe60"

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
USER_AGENT = os.environ.get("EAD_USER_AGENT", USER_AGENT)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
TOKEN_RE = re.compile(rb"eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}")
VIDEOLIB_TOKEN_RE = re.compile(r"[?&]token=([0-9a-fA-F]{32})")

PDF_EXTS = {".pdf"}
AUDIO_EXTS = {".mp3", ".m4a", ".ogg", ".wav", ".aac", ".opus", ".flac"}
VIDEO_EXTS = {".mp4", ".m3u8", ".webm", ".mov", ".m4v", ".ts"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".bmp", ".ico", ".avif"}

PDF_KEYS = {"pdf", "url_pdf", "urlpdf", "arquivo_pdf", "arquivopdf", "link_pdf", "linkpdf"}
AUDIO_KEYS = {"url_audio", "urlaudio", "url_podcast", "urlpodcast", "podcast", "audio_url", "audiourl", "link_audio"}
VIDEO_KEYS = {"urlvideo", "url_video", "url_videoaula", "video_url", "videourl", "link_video", "url_video_player"}

_kind_words = {"pdf": "PDF", "video": "Vídeo", "audio": "Podcast"}

_thread_local = threading.local()


# ---------------------------------------------------------------------------
# Utilidades gerais
# ---------------------------------------------------------------------------

class AuthError(RuntimeError):
    pass


class DownloadError(RuntimeError):
    pass


def log(msg: str = "") -> None:
    print(msg, flush=True)


def _session() -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": USER_AGENT})
        _thread_local.session = s
    return s


def http_request(
    method: str,
    url: str,
    *,
    params: Optional[dict] = None,
    data: Any = None,
    json_body: Any = None,
    headers: Optional[dict] = None,
    timeout: Any = 40,
    retries: int = 3,
    stream: bool = False,
    allow_status: Optional[set] = None,
) -> requests.Response:
    """Faz requisição HTTP com retentativas para erros temporários."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            resp = _session().request(
                method,
                url,
                params=params,
                data=data,
                json=json_body,
                headers=headers,
                timeout=timeout,
                stream=stream,
            )
            if allow_status and resp.status_code in allow_status:
                return resp
            if resp.status_code in RETRY_STATUS:
                resp.close()
                raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
            if resp.status_code >= 400:
                resp.raise_for_status()
            return resp
        except Exception as exc:  # noqa: BLE001 - retentativa genérica
            last_exc = exc
            if attempt >= retries:
                raise
            # 4xx que não sejam temporários não adianta repetir
            resp = getattr(exc, "response", None)
            if resp is not None and 400 <= resp.status_code < 500 and resp.status_code not in RETRY_STATUS:
                raise
            time.sleep(min(2 ** attempt, 8))
    assert last_exc is not None
    raise last_exc


def get_json(
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    timeout: float = 40,
    retries: int = 2,
) -> Any:
    resp = http_request("GET", url, params=params, headers=headers, timeout=timeout, retries=retries)
    return resp.json()


def fetch_text(url: str, *, timeout: float = 40, retries: int = 3) -> str:
    resp = http_request("GET", url, timeout=timeout, retries=retries)
    content = resp.content
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        return content.decode(resp.encoding or "latin-1", errors="replace")


def safe_name(value: Any, max_len: int = 90) -> str:
    """Normaliza um nome para uso seguro em arquivos/pastas."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r'[<>:"/\\|?*]', "-", text)
    text = re.sub(r"\s+", " ", text).strip(" .-")
    if len(text) > max_len:
        text = text[:max_len].rstrip(" .-")
    # Limita também em bytes (nomes de arquivo em Linux têm limite de 255 bytes)
    while len(text.encode("utf-8")) > 210 and len(text) > 10:
        text = text[:-1].rstrip(" .-")
    return text or "Sem titulo"


def url_ext(url: str) -> str:
    try:
        return Path(unquote(urlparse(url).path)).suffix.lower()
    except Exception:
        return ""


def file_stem_from_url(url: str, fallback: str = "arquivo") -> str:
    try:
        name = Path(unquote(urlparse(url).path)).name
        stem = Path(name).stem
        return safe_name(stem or fallback, 70)
    except Exception:
        return fallback


def period_sort_key(period: str) -> tuple[int, ...]:
    nums = [int(x) for x in re.findall(r"\d+", period or "")[:2]]
    while len(nums) < 2:
        nums.append(0)
    return tuple(nums)


def extract_numcode_from_path(path: str) -> Optional[str]:
    """Extrai códigos numéricos de temas (ex.: 04703, /ti/04703, /en/105670)."""
    path = unquote(path or "")
    match = re.search(r"/(\d{4,6})(?:/|$)", path)
    return match.group(1) if match else None


def extract_videolib_token(url: str) -> Optional[str]:
    if not url:
        return None
    host = (urlparse(url).netloc or "").lower()
    if "yduqs.videolib.live" not in host:
        return None
    match = VIDEOLIB_TOKEN_RE.search(url)
    return match.group(1).lower() if match else None


def decode_jwt_payload(token: str) -> Optional[dict]:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload.encode("ascii")))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Autenticação (extrai o access token do perfil do Chrome)
# ---------------------------------------------------------------------------

def find_access_tokens_in_browser_profiles() -> list[str]:
    home = Path.home()
    roots = [
        home / ".config" / "google-chrome",
        home / ".config" / "chromium",
        home / ".config" / "BraveSoftware" / "Brave-Browser",
        home / ".config" / "microsoft-edge",
        home / "snap" / "chromium" / "common" / "chromium",
    ]
    found: dict[str, int] = {}
    now = time.time()
    for root in roots:
        if not root.exists():
            continue
        for leveldb in root.glob("*/Local Storage/leveldb"):
            if not leveldb.is_dir():
                continue
            for file in leveldb.iterdir():
                if not file.is_file():
                    continue
                try:
                    raw = file.read_bytes()
                except OSError:
                    continue
                for match in TOKEN_RE.finditer(raw):
                    try:
                        token = match.group(0).decode("ascii")
                    except UnicodeDecodeError:
                        continue
                    payload = decode_jwt_payload(token)
                    if not payload:
                        continue
                    aud = payload.get("aud")
                    if isinstance(aud, list):
                        aud_ok = MSAL_AUDIENCE in aud
                    else:
                        aud_ok = aud == MSAL_AUDIENCE
                    exp = int(payload.get("exp") or 0)
                    if aud_ok and exp > now + 60:
                        found[token] = max(found.get(token, 0), exp)
    return [tok for tok, _ in sorted(found.items(), key=lambda item: -item[1])]


def get_access_token(explicit: Optional[str] = None) -> tuple[str, dict]:
    candidates: list[str] = []
    if explicit:
        candidates.append(explicit.strip().removeprefix("Bearer ").strip())
    else:
        candidates = find_access_tokens_in_browser_profiles()

    if not candidates:
        raise AuthError(
            "Não encontrei um token de acesso válido no Chrome. "
            "Abra https://estudante.estacio.br no Chrome, faça login novamente "
            "e rode o script outra vez (ou passe --token <token>)."
        )

    last_error: Optional[Exception] = None
    for token in candidates[:10]:
        try:
            resp = http_request(
                "GET",
                API_BASE + "/me",
                headers={"Authorization": "Bearer " + token, "Accept": "application/json"},
                timeout=20,
                retries=0,
                allow_status={401, 403},
            )
            if resp.status_code == 200:
                data = resp.json()
                return token, data
            last_error = RuntimeError(f"HTTP {resp.status_code}")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise AuthError(
        "O token de acesso não foi aceito pela API do portal "
        f"({last_error}). Faça login novamente em https://estudante.estacio.br "
        "ou passe um token novo com --token."
    )


# ---------------------------------------------------------------------------
# Montagem do manifesto de disciplinas/temas
# ---------------------------------------------------------------------------

def _auth_headers(token: str) -> dict:
    return {"Authorization": "Bearer " + token, "Accept": "application/json"}


def _choose_tema_ordem(raw: Any, fallback: int) -> int:
    if isinstance(raw, bool):
        return fallback
    if isinstance(raw, (int, float)):
        return int(raw) or fallback
    if isinstance(raw, str):
        match = re.search(r"\d+", raw)
        if match:
            return int(match.group()) or fallback
    return fallback


def build_manifest(token: str) -> dict:
    headers = _auth_headers(token)
    me = get_json(API_BASE + "/me", headers=headers, retries=1)
    if not isinstance(me, dict):
        raise RuntimeError("Resposta inesperada de /rest/me")

    candidates: dict[str, dict] = {}
    for matricula_info in me.get("matriculas") or []:
        matricula = str(matricula_info.get("matricula") or "").strip()
        if not matricula:
            continue
        periods: list[str] = []
        current = str(matricula_info.get("periodo") or "").strip()
        if current:
            periods.append(current.replace(" ", "_"))
        for previous in matricula_info.get("periodosAnteriores") or []:
            p = str(previous).strip()
            if p and p not in periods:
                periods.append(p)

        for period in periods:
            try:
                resp = http_request(
                    "GET",
                    API_BASE + "/turmas",
                    params={"matricula": matricula, "periodo": period},
                    headers=headers,
                    timeout=30,
                    retries=1,
                )
                turmas = resp.json()
            except Exception as exc:  # noqa: BLE001
                log(f"  aviso: falha ao listar turmas de {period}: {exc}")
                continue
            if not isinstance(turmas, list):
                continue

            for item in turmas:
                turma_id = item if isinstance(item, str) else (item.get("id") if isinstance(item, dict) else None)
                if not turma_id:
                    continue
                try:
                    detail = get_json(
                        f"{API_BASE}/turmas/{turma_id}",
                        params={"matricula": matricula},
                        headers=headers,
                        retries=1,
                    )
                except Exception as exc:  # noqa: BLE001
                    log(f"  aviso: falha ao obter turma {turma_id}: {exc}")
                    continue
                if not isinstance(detail, dict):
                    continue
                disciplina = detail.get("disciplina") or {}
                codigo = str(disciplina.get("codigo") or detail.get("codigoDisciplina") or "").strip()
                if not codigo:
                    continue
                ids_temas = [str(x) for x in (disciplina.get("idsTemas") or [])]
                # Remove ids duplicados mantendo a ordem
                ids_temas = list(dict.fromkeys(ids_temas))

                arquivos = []
                for obj in disciplina.get("objetos") or []:
                    if not isinstance(obj, dict):
                        continue
                    obj_url = str(obj.get("url") or "").strip()
                    if not obj_url:
                        continue
                    if obj_url.startswith("/"):
                        obj_url = urljoin(PORTAL_BASE, obj_url)
                    if url_ext(obj_url) == ".pdf" or str(obj.get("tipo") or "").upper() == "ARQUIVO":
                        arquivos.append({"titulo": obj.get("titulo") or "Arquivo", "url": obj_url})

                period_label = str(detail.get("periodoAcademico") or period.replace("_", " "))
                candidate = {
                    "codigo": codigo,
                    "nome": str(disciplina.get("nome") or detail.get("nome") or codigo),
                    "turma": str(turma_id),
                    "matricula": matricula,
                    "periodo": period_label,
                    "situacao": detail.get("situacao"),
                    "idsTemas": ids_temas,
                    "arquivos": arquivos,
                    "_sort": (period_sort_key(period), len(ids_temas)),
                }
                existing = candidates.get(codigo)
                if existing is None or candidate["_sort"] > existing["_sort"]:
                    candidates[codigo] = candidate

    selected = sorted(candidates.values(), key=lambda s: (tuple(-x for x in period_sort_key(s["periodo"])), s["codigo"]))

    def fetch_temas(subject: dict) -> list[dict]:
        temas: list[dict] = []
        for idx, tema_id in enumerate(subject.get("idsTemas") or []):
            try:
                tema = get_json(
                    f"{API_BASE}/turmas/{subject['turma']}/temas/{quote(tema_id, safe='')}",
                    params={"matricula": subject["matricula"]},
                    headers=headers,
                    retries=1,
                )
            except Exception as exc:  # noqa: BLE001
                log(f"  aviso: falha ao obter tema {tema_id} de {subject['codigo']}: {exc}")
                tema = None
            if isinstance(tema, dict):
                temas.append(
                    {
                        "id": str(tema.get("id") or tema_id),
                        "titulo": str(tema.get("titulo") or tema_id),
                        "ordem": _choose_tema_ordem(tema.get("ordem"), idx + 1),
                        "conteudos": tema.get("conteudos") or [],
                    }
                )
            else:
                temas.append({"id": tema_id, "titulo": tema_id, "ordem": idx + 1, "conteudos": []})
        return temas

    log(f"Buscando temas de {len(selected)} disciplinas...")
    with ThreadPoolExecutor(max_workers=6) as executor:
        temas_por_disciplina = list(executor.map(fetch_temas, selected))

    subjects = []
    for subject, temas in zip(selected, temas_por_disciplina):
        # Não salva dados pessoais/acadêmicos no manifest (nome, id, matrícula, turma).
        subjects.append({
            "codigo": subject.get("codigo"),
            "nome": subject.get("nome"),
            "periodo": subject.get("periodo"),
            "arquivos": subject.get("arquivos") or [],
            "temas": temas,
        })

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "subjects": subjects,
    }


def save_manifest(manifest: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Extração de mídias
# ---------------------------------------------------------------------------

@dataclass
class MediaItem:
    kind: str  # pdf | video | audio
    seq: int
    label: str
    url: Optional[str] = None
    token: Optional[str] = None
    ext: str = ".bin"


class MediaCollector:
    def __init__(self) -> None:
        self.items: list[MediaItem] = []
        self.seen: set[tuple[str, str]] = set()
        self.counts = {"pdf": 0, "video": 0, "audio": 0}

    def _add(self, kind: str, *, label: str, url: Optional[str] = None,
             token: Optional[str] = None, ext: Optional[str] = None) -> bool:
        if kind not in ("pdf", "video", "audio"):
            return False
        if kind == "video" and token:
            key = (kind, "token:" + token.lower())
            token = token.lower()
        else:
            if not url:
                return False
            url = html_lib.unescape(str(url).strip())
            if url.startswith("//"):
                url = "https:" + url
            if not url.startswith(("http://", "https://")):
                return False
            key = (kind, url.split("#", 1)[0])
        if key in self.seen:
            return False
        self.seen.add(key)
        if ext is None:
            if kind == "pdf":
                ext = ".pdf"
            elif kind == "audio":
                ext = url_ext(url or "") or ".mp3"
                if ext not in AUDIO_EXTS:
                    ext = ".mp3"
            else:
                ext = ".mp4"
        self.counts[kind] += 1
        self.items.append(
            MediaItem(kind=kind, seq=self.counts[kind], label=label or "Sem título",
                      url=url, token=token, ext=ext)
        )
        return True

    def add_pdf(self, url: str, label: str = "Material do tema", ext: Optional[str] = None) -> bool:
        return self._add("pdf", label=label, url=url, ext=ext or ".pdf")

    def add_audio(self, url: str, label: str = "Podcast", ext: Optional[str] = None) -> bool:
        return self._add("audio", label=label, url=url, ext=ext)

    def add_video(self, *, url: Optional[str] = None, token: Optional[str] = None,
                  label: str = "Videoaula", ext: Optional[str] = None) -> bool:
        if not token and url:
            token = extract_videolib_token(url)
        if token:
            return self._add("video", label=label, token=token, ext=ext or ".mp4")
        return self._add("video", label=label, url=url, ext=ext or ".mp4")


def _url_media_kind(url: str, key_hint: str = "") -> Optional[str]:
    """Classifica uma URL em pdf/audio/video com base na extensão e dica do campo."""
    if not url:
        return None
    try:
        parsed = urlparse(url)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.netloc or "").lower()
    if any(h in host for h in ("youtube.com", "youtu.be", "vimeo.com")):
        return "external"
    ext = Path(unquote(parsed.path)).suffix.lower()
    kh = (key_hint or "").lower()
    if ext in IMAGE_EXTS:
        return None
    if ext in PDF_EXTS or (kh in PDF_KEYS and ext not in AUDIO_EXTS | VIDEO_EXTS):
        return "pdf"
    if ext in AUDIO_EXTS or (kh in AUDIO_KEYS and ext not in PDF_EXTS | VIDEO_EXTS):
        return "audio"
    if ext in VIDEO_EXTS or (kh in VIDEO_KEYS and ext not in PDF_EXTS | AUDIO_EXTS):
        return "video"
    return None


def _extract_urls_from_text(text: str) -> list[str]:
    urls: list[str] = []
    # URLs do player Yduqs (não têm extensão de arquivo)
    for match in re.finditer(r"https?://play\.yduqs\.videolib\.live/[^\s\"'<>]+", text, re.I):
        urls.append(match.group(0).rstrip(").,;"))
    # URLs de mídia com extensão
    pattern = re.compile(
        r"https?://[^\s\"'<>]+?\.(?:pdf|mp3|mp4|m3u8|webm|ogg|wav|m4a|aac|opus|flac)"
        r"(?:\?[^\s\"'<>]*)?",
        re.I,
    )
    urls.extend(match.group(0).rstrip(").,;") for match in pattern.finditer(text))
    return urls


def _classify_and_add(url: str, key_hint: str, label: str, collector: MediaCollector) -> None:
    url = html_lib.unescape(str(url).strip())
    if url.startswith("//"):
        url = "https:" + url
    if not url.startswith(("http://", "https://")):
        return
    token = extract_videolib_token(url)
    if token:
        collector.add_video(token=token, label=label)
        return
    kind = _url_media_kind(url, key_hint)
    if kind == "pdf":
        collector.add_pdf(url, label=label)
    elif kind == "audio":
        collector.add_audio(url, label=label)
    elif kind == "video":
        ext = url_ext(url)
        if ext not in VIDEO_EXTS or ext == ".m3u8":
            ext = ".mp4"
        collector.add_video(url=url, label=label, ext=ext)


def walk_media_json(obj: Any, collector: MediaCollector, ctx: str, key_hint: Optional[str] = None) -> None:
    """Percorre JSON de conteúdo (Scientia) coletando PDFs, áudios e vídeos."""
    if isinstance(obj, dict):
        local_ctx = ctx
        card_title = obj.get("titulo_card")
        if isinstance(card_title, str) and card_title.strip():
            title = card_title.strip()
            if title.lower() not in local_ctx.lower() and title.lower() not in ("podcast", "vídeo", "video"):
                local_ctx = f"{ctx} - {title}"

        mime = str(obj.get("mime") or "").lower()
        ext_field = str(obj.get("ext") or "").lower()
        default_hint: Optional[str] = None
        if "pdf" in mime or ext_field == ".pdf":
            default_hint = "pdf"
        elif mime.startswith("audio/") or ext_field in AUDIO_EXTS:
            default_hint = "audio"
        elif mime.startswith("video/") or ext_field in VIDEO_EXTS:
            default_hint = "video"

        skip_keys = {
            "__component", "id", "documentId", "createdAt", "updatedAt", "publishedAt",
            "locale", "imagem", "imagem_sensivel", "icone", "icone_card", "imagem_capa",
            "imagem_capa_creditos", "formats", "previewUrl", "provider", "provider_metadata",
            "folderPath", "hash", "alternativeText", "caption", "width", "height",
        }
        for key, value in obj.items():
            if key in skip_keys:
                continue
            hint = default_hint if key in ("url", "link") and default_hint else key
            walk_media_json(value, collector, local_ctx, hint)
        return

    if isinstance(obj, list):
        for value in obj:
            walk_media_json(value, collector, ctx, key_hint)
        return

    if isinstance(obj, str):
        text = obj.strip()
        if not text:
            return
        if text.startswith(("http://", "https://")) and not re.search(r"\s", text):
            _classify_and_add(text, key_hint or "", ctx, collector)
            return
        if len(text) <= 12000 and ("http://" in text or "https://" in text or "token=" in text):
            for url in _extract_urls_from_text(text):
                _classify_and_add(url, key_hint or "", ctx, collector)


def fetch_sci_theme(numcode: str, collector: MediaCollector, *, include_pdf: bool = True) -> bool:
    """Obtém conteúdo do tema na API Scientia (portal novo) e adiciona mídias.

    Retorna True se encontrou conteúdo aproveitável (PDF, vídeo ou podcast),
    permitindo que o chamador faça fallback para páginas antigas quando a API
    não tiver o tema migrado.
    """
    numcode = str(numcode)
    before = len(collector.items)
    try:
        initial = get_json(f"{SCIENTIA_API}/conteudo-inicial-numcode/{quote(numcode, safe='')}", retries=1)
    except Exception:
        return False
    if not isinstance(initial, dict):
        return False

    pdf = initial.get("pdf")
    if include_pdf and isinstance(pdf, dict) and pdf.get("url"):
        collector.add_pdf(str(pdf["url"]), label="Material do tema")

    # Campos de áudio/vídeo de introdução e encerramento (quando existirem)
    for field, label in (
        ("intro_video", "Introdução"),
        ("intro_audio", "Áudio de introdução"),
        ("end_videos", "Encerramento"),
        ("end_audios", "Áudio de encerramento"),
    ):
        value = initial.get(field)
        if value:
            walk_media_json(value, collector, label)

    walk_media_json(initial.get("conteudo_introducao"), collector, "Introdução")
    if initial.get("documentos"):
        walk_media_json(initial.get("documentos"), collector, "Documentos do tema")

    try:
        estrutura = get_json(f"{SCIENTIA_API}/estrutura-tema-numcode/{quote(numcode, safe='')}", retries=1)
    except Exception:
        estrutura = {}
    modules = []
    if isinstance(estrutura, dict) and estrutura.get("modulos"):
        modules = estrutura.get("modulos") or []
    elif initial.get("modulos"):
        modules = initial.get("modulos") or []

    nc_jobs: list[tuple[int, dict, str, dict]] = []
    for mi, module in enumerate(modules, start=1):
        if not isinstance(module, dict):
            continue
        module_title = str(module.get("titulo_modulo") or f"Módulo {mi}")
        for nc in module.get("nucleosConceituais") or []:
            if not isinstance(nc, dict):
                continue
            slug = str(nc.get("slug") or "").strip()
            if slug:
                nc_jobs.append((mi, nc, module_title, nc))

    if nc_jobs:
        unique_slugs = list(dict.fromkeys(str(job[3].get("slug")) for job in nc_jobs))
        slug_to_data: dict[str, Any] = {}

        def fetch_nc(slug: str) -> tuple[str, Any]:
            try:
                data = get_json(
                    f"{SCIENTIA_API}/conteudo-nc/{quote(slug, safe='')}",
                    timeout=40,
                    retries=1,
                )
                return slug, data
            except Exception:
                return slug, None

        with ThreadPoolExecutor(max_workers=8) as executor:
            for slug, data in executor.map(fetch_nc, unique_slugs):
                slug_to_data[slug] = data

        for mi, _nc, module_title, nc in nc_jobs:
            slug = str(nc.get("slug"))
            data = slug_to_data.get(slug)
            if not isinstance(data, dict):
                log(f"  aviso: falha ao carregar NC {nc.get('titulo_nc') or slug} (tema {numcode})")
                continue
            nc_title = str(data.get("titulo_nc") or nc.get("titulo_nc") or "Núcleo conceitual")
            ctx = f"Módulo {mi} - {module_title} - {nc_title}"
            walk_media_json(data.get("conteudo"), collector, ctx)
            if data.get("nc_video"):
                walk_media_json(data.get("nc_video"), collector, ctx)
            if data.get("nc_audio"):
                walk_media_json(data.get("nc_audio"), collector, ctx)

    walk_media_json(initial.get("conteudo_conclusao"), collector, "Conclusão")
    return len(collector.items) > before


def _extract_quoted_media_urls(text: str) -> list[str]:
    """Extrai URLs/arquivos de mídia de atributos HTML/JS (páginas antigas)."""
    result: list[str] = []
    seen = set()
    for match in re.finditer(r"""(["'])([^"'\r\n<>]{1,500}?)\1""", text):
        value = html_lib.unescape(match.group(2)).strip()
        if not value or len(value) > 450:
            continue
        low = value.lower()
        if low.startswith(("data:", "javascript:", "mailto:", "tel:", "blob:", "#")):
            continue
        if not re.search(r"\.(?:pdf|mp3|mp4|m3u8|webm|ogg|wav|m4a|aac|opus|flac)(?:\?|#|$)", low):
            continue
        # Evita pegar strings que são apenas trechos de código com espaços/quebras
        if " " in value and not re.search(r"\.(?:pdf|mp3|mp4|m3u8|webm|ogg|wav|m4a|aac)\s*(?:\?|#|$)", low):
            # nomes de arquivo com espaço são comuns em PDFs antigos; mantém se parecer caminho/URL
            if not re.match(r"^(?:https?://|\.{0,2}/|[A-Za-z0-9_\-]+/)", value):
                continue
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def fetch_old_media(
    url: str,
    collector: MediaCollector,
    label: str,
    *,
    follow_hub: bool = True,
) -> int:
    """Extrai mídias de páginas antigas do repositório/webaula (stecine)."""
    before = len(collector.items)
    try:
        root_resp = http_request("GET", url, timeout=35, retries=2)
    except Exception as exc:  # noqa: BLE001
        log(f"  aviso: falha ao abrir página antiga {url}: {exc}")
        return 0
    content = root_resp.content
    try:
        root_html = content.decode("utf-8")
    except UnicodeDecodeError:
        root_html = content.decode(root_resp.encoding or "latin-1", errors="replace")

    base_parsed = urlparse(url)
    base_path = base_parsed.path or "/"
    page_dir = base_path.rsplit("/", 1)[0] + "/"
    is_root_hub = base_path.endswith("/") or base_path.lower().endswith("/index.html")

    pages: list[tuple[str, str, Optional[str]]] = [(url, label, root_html)]
    seen_pages = {url.split("#", 1)[0]}

    if follow_hub and is_root_hub:
        for href in re.findall(r"""<a\b[^>]*\bhref\s*=\s*["']([^"']+)["']""", root_html, re.I):
            href = html_lib.unescape(href.strip())
            if not href or href.startswith(("#", "javascript:", "mailto:", "tel:")):
                continue
            link = urljoin(url, href).split("#", 1)[0]
            link_parsed = urlparse(link)
            if link_parsed.scheme not in ("http", "https") or link_parsed.netloc != base_parsed.netloc:
                continue
            if not link_parsed.path.startswith(page_dir):
                continue
            rel = link_parsed.path[len(page_dir):]
            # Apenas subpáginas em subdiretórios (ex.: experiencia-tradicional/index.html)
            if "/" not in rel.strip("/") or not rel:
                continue
            if not (link_parsed.path.lower().endswith(".html") or link_parsed.path.endswith("/")):
                continue
            if link in seen_pages:
                continue
            seen_pages.add(link)
            rel_clean = rel.strip("/")
            rel_clean = re.sub(r"(?:^|/)index\.html$", "", rel_clean)
            if not rel_clean:
                rel_clean = rel.strip("/")
            sub_label = f"{label} - {rel_clean.replace('/', ' - ')}"
            try:
                resp = http_request("GET", link, timeout=35, retries=2)
                try:
                    sub_html = resp.content.decode("utf-8")
                except UnicodeDecodeError:
                    sub_html = resp.content.decode(resp.encoding or "latin-1", errors="replace")
                pages.append((link, sub_label, sub_html))
            except Exception as exc:  # noqa: BLE001
                log(f"  aviso: falha ao abrir subpágina {link}: {exc}")
            if len(pages) >= 25:
                break

    for page_url, page_label, page_html in pages:
        if page_html is None:
            continue

        # 1) Players Yduqs
        tokens_seen = set()
        for match in re.finditer(
            r"play\.yduqs\.videolib\.live/[^\s\"'<>]*?[?&]token=([0-9a-fA-F]{32})",
            page_html,
            re.I,
        ):
            token = match.group(1).lower()
            if token in tokens_seen:
                continue
            tokens_seen.add(token)
            collector.add_video(token=token, label=page_label)

        # 2) PDFs, MP3s, MP4s etc. referenciados na página
        for raw_url in _extract_quoted_media_urls(page_html):
            full_url = urljoin(page_url, raw_url)
            full_url = full_url.split("#", 1)[0]
            if not full_url.startswith(("http://", "https://")):
                continue
            if full_url == page_url or full_url.rstrip("/") == url.rstrip("/"):
                continue
            ext = url_ext(full_url)
            if ext == ".pdf":
                collector.add_pdf(full_url, label=f"{page_label} - {file_stem_from_url(full_url)}")
            elif ext in AUDIO_EXTS:
                collector.add_audio(full_url, label=f"{page_label} - {file_stem_from_url(full_url)}")
            elif ext in VIDEO_EXTS:
                collector.add_video(url=full_url, label=f"{page_label} - {file_stem_from_url(full_url)}")

        # 3) Vídeos externos (YouTube/Vimeo) não são baixados sem yt-dlp
        if re.search(r"(?:youtube\.com/embed/|youtu\.be/|player\.vimeo\.com/video/)", page_html, re.I):
            if not hasattr(fetch_old_media, "_warned_external"):
                fetch_old_media._warned_external = set()  # type: ignore[attr-defined]
            warn_set = fetch_old_media._warned_external  # type: ignore[attr-defined]
            if page_url not in warn_set:
                warn_set.add(page_url)
                log(f"  aviso: página contém vídeo externo (YouTube/Vimeo) não suportado: {page_url}")

    return len(collector.items) - before


def resolve_content_link(
    url: str,
    tema_title: str,
    co_titulo: str,
    collector: MediaCollector,
) -> None:
    url = html_lib.unescape(str(url or "").strip())
    if not url:
        return
    if url.startswith("//"):
        url = "https:" + url

    token = extract_videolib_token(url)
    if token:
        collector.add_video(token=token, label="Videoaula de revisão" if "revis" in co_titulo.lower() else (co_titulo or tema_title))
        return

    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    ext = url_ext(url)
    if ext == ".pdf":
        collector.add_pdf(url, label=file_stem_from_url(url))
        return
    if ext in AUDIO_EXTS:
        collector.add_audio(url, label=file_stem_from_url(url))
        return
    if ext in VIDEO_EXTS:
        collector.add_video(url=url, label=(co_titulo or tema_title) + " - " + file_stem_from_url(url))
        return

    if host.endswith("conteudo.ensineme.com.br"):
        numcode = extract_numcode_from_path(parsed.path)
        if numcode and fetch_sci_theme(numcode, collector):
            return
        log(f"  aviso: não foi possível extrair mídias de {url}")
        return

    if "stecine.azureedge.net" in host or "stecine.blob.core.windows.net" in host:
        # O portal ainda aponta para a página antiga nesses temas. Ela costuma
        # ter os vídeos exibidos ao aluno, enquanto o tema migrado na API
        # Scientia pode ter mais videoaulas/PDFs. Coletamos os dois e deixamos
        # o coletor remover duplicatas (mesmo token/URL).
        before = len(collector.items)
        pdf_before = collector.counts["pdf"]
        fetch_old_media(url, collector, co_titulo or tema_title)
        old_got_pdf = collector.counts["pdf"] > pdf_before
        numcode = extract_numcode_from_path(parsed.path)
        if numcode:
            fetch_sci_theme(numcode, collector, include_pdf=not old_got_pdf)
        if len(collector.items) == before:
            log(f"  aviso: nenhuma mídia encontrada em {url}")
        return

    if "cdn-videolib-cms.ensineme.com.br" in host:
        before = len(collector.items)
        fetch_old_media(url, collector, co_titulo or tema_title, follow_hub=False)
        if len(collector.items) == before:
            log(f"  aviso: nenhuma mídia encontrada em {url}")
        return

    if "sway.office.com" in host:
        log(f"  aviso: conteúdo Sway ignorado (não é PDF/vídeo/podcast direto): {url}")
        return

    # Outros hosts: tenta baixar como página HTML de onde seja possível extrair mídia
    if host:
        before = len(collector.items)
        fetch_old_media(url, collector, co_titulo or tema_title, follow_hub=False)
        if len(collector.items) == before:
            log(f"  aviso: link não suportado: {url}")
    else:
        log(f"  aviso: link inválido/ignorado: {url}")


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

def _ensure_ffmpeg() -> str:
    path = shutil.which("ffmpeg")
    if not path:
        raise DownloadError("ffmpeg não encontrado no PATH. Instale o ffmpeg para baixar vídeos.")
    return path


def _resolve_videolib_player(token: str) -> tuple[str, str]:
    headers = {
        "Ocp-Apim-Subscription-Key": VIDEOLIB_SUBSCRIPTION_KEY,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    resp = http_request(
        "POST",
        VIDEOLIB_PLAYER_API,
        params={"token": token},
        headers=headers,
        data=b"",
        timeout=40,
        retries=4,
    )
    data = resp.json()
    player = data.get("player") if isinstance(data, dict) else None
    if not isinstance(player, dict):
        raise DownloadError(f"Player não retornou dados para o token {token}")
    if player.get("drm") or player.get("playbackProtection"):
        raise DownloadError("Vídeo protegido por DRM; não é possível baixar.")
    master_url = player.get("url") or player.get("urlDynamic")
    if not master_url:
        raise DownloadError("Player não informou URL de vídeo.")
    usuario = data.get("usuario") if isinstance(data, dict) else None
    jwt = str(usuario.get("jwt") or "") if isinstance(usuario, dict) else ""
    return str(master_url), jwt


def resolve_videolib(token: str) -> str:
    return _resolve_videolib_player(token)[0]


def _videolib_download_url(token: str, jwt: str, *, original: bool) -> Optional[str]:
    """Consulta a API de download do player e retorna a URL progressiva (alta ou processada)."""
    if not jwt:
        return None
    headers = {
        "Ocp-Apim-Subscription-Key": VIDEOLIB_SUBSCRIPTION_KEY,
        "Accept": "application/json",
        "Authorization": jwt,
    }
    try:
        resp = http_request(
            "GET",
            VIDEOLIB_DOWNLOAD_API,
            params={
                "token": token,
                "versao": "default",
                "isAlta": "S" if original else "N",
                "isAudio": "N",
            },
            headers=headers,
            timeout=40,
            retries=2,
        )
        data = resp.json()
    except Exception:  # noqa: BLE001
        return None
    uri = data.get("URI") if isinstance(data, dict) else None
    return str(uri) if uri else None


def _hls_absolutize(playlist_url: str, uri: str, query: str) -> str:
    """Resolve uma URI relativa do HLS e anexa a query assinada quando necessário."""
    abs_url = urljoin(playlist_url, uri)
    if query and "?" not in uri:
        abs_url += ("&" if "?" in abs_url else "?") + query
    return abs_url


def _rewrite_hls_playlist(playlist_url: str, playlist_text: str, query: str) -> list[str]:
    """Deixa todas as URIs de uma playlist HLS absolutas, preservando a assinatura."""
    uri_re = re.compile(r'URI="([^"]+)"')

    def absolutize(uri: str) -> str:
        return _hls_absolutize(playlist_url, uri, query)

    rewritten: list[str] = []
    for line in playlist_text.splitlines():
        stripped = line.strip()
        if not stripped:
            rewritten.append(line)
            continue
        if stripped.startswith("#"):
            if 'URI="' in line:
                line = uri_re.sub(lambda m: 'URI="' + absolutize(m.group(1)) + '"', line)
            rewritten.append(line)
            continue
        rewritten.append(absolutize(stripped))
    return rewritten


def _parse_hls_attrs(line: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in re.finditer(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)', line):
        attrs[match.group(1)] = match.group(2).strip('"')
    return attrs


def _choose_hls_audio(master_text: str) -> Optional[str]:
    """Escolhe uma faixa de áudio separada (#EXT-X-MEDIA TYPE=AUDIO) do master."""
    best: Optional[tuple[int, str]] = None
    for line in master_text.splitlines():
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        attrs = _parse_hls_attrs(line[len("#EXT-X-MEDIA:"):])
        if attrs.get("TYPE", "").upper() != "AUDIO":
            continue
        uri = attrs.get("URI")
        if not uri:
            continue
        lang = attrs.get("LANGUAGE", "").lower()
        score = 0
        if lang == "pt" or lang.startswith("pt-") or lang.startswith("pt_"):
            score += 2
        if attrs.get("DEFAULT", "").upper() == "YES":
            score += 1
        if best is None or score > best[0]:
            best = (score, uri)
    return best[1] if best else None


def _choose_hls_variant(master_url: str, master_text: str) -> tuple[str, str]:
    """Escolhe a maior resolução do master HLS e retorna (url, texto)."""
    lines = master_text.splitlines()
    best: Optional[tuple[tuple[int, int], str]] = None
    for idx, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF"):
            continue
        uri = None
        for nxt in lines[idx + 1:]:
            stripped = nxt.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                continue
            uri = stripped
            break
        if not uri:
            continue
        res = re.search(r"RESOLUTION=(\d+)x(\d+)", line)
        bw = re.search(r"BANDWIDTH=(\d+)", line)
        score = (int(res.group(2)) if res else 0, int(bw.group(1)) if bw else 0)
        if best is None or score > best[0]:
            best = (score, uri)

    if best is None:
        return master_url, master_text

    uri = best[1]
    master_query = urlparse(master_url).query
    variant_url = _hls_absolutize(master_url, uri, master_query)
    variant_text = fetch_text(variant_url, timeout=45, retries=3)
    return variant_url, variant_text


def download_hls(master_url: str, dest: Path) -> None:
    """Baixa playlist HLS preservando query string assinada nos segmentos."""
    ffmpeg = _ensure_ffmpeg()
    master_text = fetch_text(master_url, timeout=45, retries=3)
    master_query = urlparse(master_url).query
    audio_media_uri = _choose_hls_audio(master_text)

    variant_url, variant_text = _choose_hls_variant(master_url, master_text)
    # Pode haver master aninhado (raro)
    while "#EXT-X-STREAM-INF" in variant_text and "#EXTINF" not in variant_text:
        if not audio_media_uri:
            audio_media_uri = _choose_hls_audio(variant_text)
        variant_url, variant_text = _choose_hls_variant(variant_url, variant_text)

    variant_query = urlparse(variant_url).query
    video_lines = _rewrite_hls_playlist(variant_url, variant_text, variant_query)

    audio_lines: Optional[list[str]] = None
    if audio_media_uri:
        audio_url = _hls_absolutize(master_url, audio_media_uri, master_query)
        audio_text = fetch_text(audio_url, timeout=45, retries=3)
        while "#EXT-X-STREAM-INF" in audio_text and "#EXTINF" not in audio_text:
            audio_url, audio_text = _choose_hls_variant(audio_url, audio_text)
        audio_query = urlparse(audio_url).query
        audio_lines = _rewrite_hls_playlist(audio_url, audio_text, audio_query)

    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.stem + ".part" + dest.suffix)
    if part.exists():
        part.unlink()

    with tempfile.TemporaryDirectory(prefix="ead_hls_") as tmpdir:
        playlist_path = Path(tmpdir) / "playlist.m3u8"
        playlist_path.write_text("\n".join(video_lines) + "\n", encoding="utf-8")
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            # Alguns segmentos HLS do CDN vêm truncados; descarta os pacotes
            # corrompidos em vez de abortar o vídeo inteiro.
            "-fflags", "+discardcorrupt",
            "-err_detect", "ignore_err",
            "-i", str(playlist_path),
        ]
        if audio_lines is not None:
            audio_path = Path(tmpdir) / "audio.m3u8"
            audio_path.write_text("\n".join(audio_lines) + "\n", encoding="utf-8")
            cmd += [
                "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
                "-fflags", "+discardcorrupt",
                "-err_detect", "ignore_err",
                "-i", str(audio_path),
            ]
            cmd += ["-map", "0:v:0?", "-map", "1:a:0?"]
        else:
            cmd += ["-map", "0:v:0?", "-map", "0:a:0?"]
        cmd += [
            "-c", "copy",
            "-movflags", "+faststart",
            str(part),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        except subprocess.TimeoutExpired:
            if part.exists():
                part.unlink()
            raise DownloadError("ffmpeg excedeu o tempo limite ao baixar vídeo.")
        if proc.returncode != 0 or not part.exists() or part.stat().st_size == 0:
            err = (proc.stderr or proc.stdout or "").strip()[-1200:]
            if part.exists():
                part.unlink()
            raise DownloadError(f"ffmpeg falhou: {err or 'erro desconhecido'}")
        part.replace(dest)


def download_file(url: str, dest: Path, *, expect_pdf: bool = False, retries: int = 4) -> None:
    """Baixa um arquivo direto (PDF, MP3 etc.) com retentativas e arquivo .part."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            if part.exists():
                part.unlink()
            with _session().get(url, stream=True, timeout=(20, 90)) as resp:
                if resp.status_code in RETRY_STATUS:
                    raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                resp.raise_for_status()
                with open(part, "wb") as handle:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if chunk:
                            handle.write(chunk)
            if not part.exists() or part.stat().st_size == 0:
                raise DownloadError("arquivo baixado vazio")
            if expect_pdf:
                with open(part, "rb") as handle:
                    head = handle.read(5)
                if not head.startswith(b"%PDF"):
                    # Alguns servidores podem mandar octet-stream; verifica se é HTML de erro
                    if head.lstrip().lower().startswith(b"<"):
                        raise DownloadError("servidor retornou HTML em vez de PDF")
            part.replace(dest)
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if part.exists():
                try:
                    part.unlink()
                except OSError:
                    pass
            if attempt >= retries:
                raise
            time.sleep(min(2 ** attempt, 8))
    assert last_exc is not None
    raise last_exc


def _download_progressive_video(url: str, dest: Path) -> None:
    """Baixa um vídeo progressivo; se vier em .mov, remuxa para .mp4 sem recodificar."""
    ext = url_ext(url) or ".mp4"
    if ext == ".mp4":
        download_file(url, dest)
        return
    tmp = dest.with_name(dest.name + ".orig" + ext)
    part = dest.with_name(dest.name + ".part")
    try:
        download_file(url, tmp)
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            tmp.replace(dest)
            return
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel", "error",
            "-y",
            "-i", str(tmp),
            "-map", "0:v:0?",
            "-map", "0:a:0?",
            "-c", "copy",
            "-movflags", "+faststart",
            "-f", "mp4",
            str(part),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
        if proc.returncode != 0 or not part.exists() or part.stat().st_size == 0:
            err = (proc.stderr or proc.stdout or "").strip()[-1200:]
            if part.exists():
                part.unlink()
            raise DownloadError(f"ffmpeg falhou ao converter vídeo original: {err or 'erro desconhecido'}")
        part.replace(dest)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} GB"


def download_item(
    item: MediaItem,
    folder: Path,
    *,
    prefer_original: bool = True,
) -> tuple[str, Path]:
    """Baixa um item. Retorna ('ok'|'skipped', caminho)."""
    kind_word = _kind_words.get(item.kind, item.kind)
    label = safe_name(item.label or "Sem título", 82)
    filename = f"{item.seq:02d} - {kind_word} - {label}{item.ext}"
    dest = folder / filename

    if dest.exists() and dest.stat().st_size > 0:
        return "skipped", dest

    folder.mkdir(parents=True, exist_ok=True)
    if item.kind == "video":
        if item.token:
            master_url, jwt = _resolve_videolib_player(item.token)
            downloaded = False
            # Por padrão tenta primeiro o arquivo original (maior bitrate);
            # com --processado usa o MP4 processado em 1080p (arquivo único,
            # íntegro e rápido no CloudFront).
            quality_order = (True, False) if prefer_original else (False,)
            for original in quality_order:
                download_url = _videolib_download_url(item.token, jwt, original=original)
                if not download_url:
                    continue
                try:
                    _download_progressive_video(download_url, dest)
                    downloaded = True
                    break
                except Exception:  # noqa: BLE001
                    if dest.exists() and dest.stat().st_size == 0:
                        try:
                            dest.unlink()
                        except OSError:
                            pass
            if not downloaded:
                if url_ext(master_url) in (".m3u8", ""):
                    download_hls(master_url, dest)
                else:
                    download_file(master_url, dest)
        elif item.url:
            if url_ext(item.url) == ".m3u8":
                download_hls(item.url, dest)
            else:
                download_file(item.url, dest)
        else:
            raise DownloadError("vídeo sem URL/token")
    elif item.kind == "pdf":
        if not item.url:
            raise DownloadError("PDF sem URL")
        download_file(item.url, dest, expect_pdf=True)
    elif item.kind == "audio":
        if not item.url:
            raise DownloadError("áudio sem URL")
        download_file(item.url, dest)
    else:
        raise DownloadError(f"tipo de mídia desconhecido: {item.kind}")
    return "ok", dest


# ---------------------------------------------------------------------------
# Execução principal
# ---------------------------------------------------------------------------

def _tema_matches(tema: dict, filtro: str) -> bool:
    filtro = filtro.strip().lower()
    if not filtro:
        return True
    return filtro in str(tema.get("id", "")).lower() or filtro in str(tema.get("titulo", "")).lower()


def _subject_matches(subject: dict, filtro: str) -> bool:
    filtro = filtro.strip().lower()
    if not filtro:
        return True
    return filtro in str(subject.get("codigo", "")).lower() or filtro in str(subject.get("nome", "")).lower()


def collect_theme_media(tema: dict) -> MediaCollector:
    collector = MediaCollector()
    tema_title = str(tema.get("titulo") or tema.get("id") or "Tema")
    seen_links = set()
    for conteudo in tema.get("conteudos") or []:
        if not isinstance(conteudo, dict):
            continue
        url = str(conteudo.get("url") or "").strip()
        if not url or url in seen_links:
            continue
        seen_links.add(url)
        co_titulo = str(conteudo.get("titulo") or tema_title)
        resolve_content_link(url, tema_title, co_titulo, collector)
    return collector


def process_subject(
    subject: dict,
    output_dir: Path,
    *,
    dry_run: bool = False,
    tema_filter: str = "",
    prefer_original: bool = True,
) -> dict:
    codigo = subject.get("codigo") or "DISCIPLINA"
    nome = subject.get("nome") or codigo
    periodo = subject.get("periodo") or ""
    subject_dir = output_dir / f"{safe_name(codigo, 20)} - {safe_name(nome, 78)}"

    stats = {"ok": 0, "skipped": 0, "errors": 0, "media": 0}
    errors: list[str] = []

    log("")
    log("=" * 78)
    log(f"DISCIPLINA: {codigo} - {nome}")
    log(f"Período: {periodo} | Temas: {len(subject.get('temas') or [])}")
    log(f"Pasta: {subject_dir}")
    log("=" * 78)

    # Plano de ensino / arquivos da disciplina
    if not dry_run:
        used_plan_names: set[str] = set()
        for arquivo in subject.get("arquivos") or []:
            arq_url = str(arquivo.get("url") or "")
            if url_ext(arq_url) != ".pdf":
                continue
            titulo = safe_name(arquivo.get("titulo") or "Arquivo da disciplina", 70)
            base_name = f"00 - {titulo}.pdf"
            if base_name in used_plan_names:
                n = 2
                while f"00 - {titulo} ({n}).pdf" in used_plan_names:
                    n += 1
                base_name = f"00 - {titulo} ({n}).pdf"
            used_plan_names.add(base_name)
            dest = subject_dir / base_name
            if dest.exists() and dest.stat().st_size > 0:
                stats["skipped"] += 1
                continue
            try:
                download_file(arq_url, dest, expect_pdf=True)
                stats["ok"] += 1
                log(f"  [OK] Plano/arquivo: {dest.name}")
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                errors.append(f"{codigo}/{dest.name}: {exc}")
                log(f"  [ERRO] Plano/arquivo {dest.name}: {exc}")

    temas = list(subject.get("temas") or [])
    temas.sort(key=lambda t: (_choose_tema_ordem(t.get("ordem"), 9999), str(t.get("id"))))

    for idx, tema in enumerate(temas, start=1):
        tema_id = str(tema.get("id") or idx)
        tema_titulo = str(tema.get("titulo") or tema_id)
        if tema_filter and not _tema_matches(tema, tema_filter):
            continue
        ordem = _choose_tema_ordem(tema.get("ordem"), idx)
        tema_dir = subject_dir / f"{ordem:02d} - {safe_name(tema_titulo, 68)} ({safe_name(tema_id, 20)})"
        log("")
        log(f"--- Tema {ordem:02d} ({tema_id}): {tema_titulo}")

        try:
            collector = collect_theme_media(tema)
        except Exception as exc:  # noqa: BLE001
            stats["errors"] += 1
            errors.append(f"{codigo}/{tema_id}: falha ao analisar tema: {exc}")
            log(f"  [ERRO] falha ao analisar tema: {exc}")
            continue
        if not collector.items:
            log("  (nenhum PDF, vídeo ou podcast encontrado neste tema)")
            continue

        counts = {k: collector.counts[k] for k in ("pdf", "video", "audio") if collector.counts[k]}
        log(f"  Mídias encontradas: " + ", ".join(f"{v} {k}" for k, v in counts.items()))

        if dry_run:
            for item in collector.items:
                log(f"    {item.seq:02d}. [{item.kind}] {item.label} -> {item.url or 'token:' + (item.token or '')}")
            stats["media"] += len(collector.items)
            continue

        for item in collector.items:
            stats["media"] += 1
            kind_word = _kind_words.get(item.kind, item.kind)
            label = safe_name(item.label or "Sem título", 82)
            filename = f"{item.seq:02d} - {kind_word} - {label}{item.ext}"
            dest_preview = tema_dir / filename
            if dest_preview.exists() and dest_preview.stat().st_size > 0:
                stats["skipped"] += 1
                log(f"  [JÁ EXISTE] {filename}")
                continue
            log(f"  Baixando {item.seq:02d}/{len(collector.items)} [{kind_word}] {label}...")
            try:
                status, dest = download_item(item, tema_dir, prefer_original=prefer_original)
                if status == "skipped":
                    stats["skipped"] += 1
                    log(f"  [JÁ EXISTE] {dest.name}")
                else:
                    stats["ok"] += 1
                    log(f"  [OK] {dest.name} ({_format_size(dest.stat().st_size)})")
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                errors.append(f"{codigo}/{tema_id}/{filename}: {exc}")
                log(f"  [ERRO] {filename}: {exc}")

    return {"stats": stats, "errors": errors}


def _sanitize_manifest(manifest: dict) -> bool:
    """Remove campos pessoais de manifests antigos."""
    changed = False
    if "user" in manifest:
        manifest.pop("user", None)
        changed = True
    for subject in manifest.get("subjects") or []:
        if not isinstance(subject, dict):
            continue
        for key in ("matricula", "turma", "situacao", "idsTemas"):
            if key in subject:
                subject.pop(key, None)
                changed = True
    return changed


def load_cached_manifest(path: Path) -> Optional[dict]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("subjects"), list):
            if _sanitize_manifest(data):
                try:
                    save_manifest(data, path)
                except Exception:  # noqa: BLE001
                    pass
            return data
    except Exception:
        return None
    return None


def print_subjects(manifest: dict) -> None:
    subjects = manifest.get("subjects") or []
    log("")
    log(f"Total de disciplinas únicas: {len(subjects)}")
    log("")
    log(f"{'PERÍODO':<14} {'CÓDIGO':<10} {'TURMAS':>6}  DISCIPLINA")
    log("-" * 78)
    for subject in subjects:
        temas = subject.get("temas") or []
        log(
            f"{str(subject.get('periodo') or ''):<14} "
            f"{str(subject.get('codigo') or ''):<10} "
            f"{len(temas):>6}  {subject.get('nome') or ''}"
        )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Baixa PDFs, vídeos e podcasts de todas as disciplinas do portal Estácio."
    )
    parser.add_argument(
        "--output", "-o",
        default=str(Path(__file__).resolve().parent / "downloads"),
        help="Pasta de destino dos downloads (padrão: ./downloads ao lado do script)",
    )
    parser.add_argument(
        "--subject", "-s",
        default="",
        help="Filtra disciplinas por código ou parte do nome (ex.: DGT0517 ou 'APOIO')",
    )
    parser.add_argument(
        "--tema", "-t",
        default="",
        help="Filtra temas por id ou parte do título (útil para testar um tema)",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Access token do portal (opcional; por padrão é extraído do perfil do Chrome)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Apenas lista as disciplinas encontradas e sai",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Lista as mídias encontradas em cada tema sem baixar",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Usa o manifest.json salvo (não consulta a API do portal)",
    )
    parser.add_argument(
        "--processado",
        action="store_true",
        help="Usa o MP4 processado em 1080p (mais leve/rápido) em vez do vídeo original em alta qualidade",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    output_dir = Path(args.output).expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = output_dir / "manifest.json"

    if not _ensure_ffmpeg_available():
        return 2

    log("=" * 78)
    log("Downloader EAD Estácio - PDFs, vídeos e podcasts")
    log("=" * 78)

    manifest: Optional[dict] = None
    if args.use_cache:
        manifest = load_cached_manifest(manifest_path)
        if manifest is None:
            log(f"ERRO: manifest não encontrado em {manifest_path}")
            return 2
        log(f"Usando manifest salvo em {manifest_path}")
    else:
        try:
            token, _me = get_access_token(args.token or None)
            log("Autenticação OK; montando lista de disciplinas de todos os períodos...")
            manifest = build_manifest(token)
            save_manifest(manifest, manifest_path)
            log(f"Manifest salvo em {manifest_path}")
        except Exception as exc:  # noqa: BLE001
            is_auth = isinstance(exc, AuthError)
            cached = load_cached_manifest(manifest_path)
            if cached is not None:
                prefix = "AVISO" if is_auth else "AVISO: falha ao consultar o portal"
                log(f"{prefix}: {exc}")
                log(f"Usando o manifest salvo anteriormente em {manifest_path}.")
                manifest = cached
            else:
                if is_auth:
                    log(f"ERRO de autenticação: {exc}")
                else:
                    log(f"ERRO ao consultar o portal: {exc}")
                return 2

    assert manifest is not None
    subjects = [
        s for s in (manifest.get("subjects") or [])
        if _subject_matches(s, args.subject)
    ]
    if not subjects:
        log("Nenhuma disciplina encontrada com o filtro informado.")
        return 1

    if args.list:
        print_subjects({**manifest, "subjects": subjects if args.subject else manifest.get("subjects") or []})
        return 0

    log(f"Disciplinas a processar: {len(subjects)} (de {len(manifest.get('subjects') or [])} no total)")

    total = {"ok": 0, "skipped": 0, "errors": 0, "media": 0}
    all_errors: list[str] = []
    started = time.time()

    try:
        for index, subject in enumerate(subjects, start=1):
            log("")
            log(f">>> Disciplina {index}/{len(subjects)}")
            result = process_subject(
                subject,
                output_dir,
                dry_run=args.dry_run,
                tema_filter=args.tema,
                prefer_original=not args.processado,
            )
            for key in total:
                total[key] += result["stats"].get(key, 0)
            all_errors.extend(result["errors"])
    except KeyboardInterrupt:
        log("")
        log("Interrompido pelo usuário. O que já foi baixado está salvo; rode novamente para continuar.")

    elapsed = time.time() - started
    log("")
    log("=" * 78)
    log("RESUMO")
    log(f"  Baixados: {total['ok']} | Já existentes: {total['skipped']} | Erros: {total['errors']} | Mídias encontradas: {total['media']}")
    log(f"  Tempo: {elapsed / 60:.1f} min")
    if all_errors:
        log("  Falhas:")
        for err in all_errors:
            log(f"    - {err}")
    log(f"  Pasta: {output_dir}")
    log("=" * 78)
    return 0 if total["errors"] == 0 else 1


def _ensure_ffmpeg_available() -> bool:
    if shutil.which("ffmpeg"):
        return True
    log("ERRO: ffmpeg não encontrado no PATH. Instale o ffmpeg (ex.: sudo pacman -S ffmpeg) e tente novamente.")
    return False


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\nInterrompido.")
        sys.exit(130)
