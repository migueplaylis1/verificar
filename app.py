"""
Verificador de pautas en playlists de Spotify (FastAPI + OAuth).

Configura las credenciales como variables de entorno antes de ejecutar:
    export SPOTIFY_CLIENT_ID="tu_client_id"
    export SPOTIFY_CLIENT_SECRET="tu_client_secret"

En Windows (PowerShell):
    $env:SPOTIFY_CLIENT_ID="tu_client_id"
    $env:SPOTIFY_CLIENT_SECRET="tu_client_secret"

Ejecutar:
    pip install -r requirements.txt
    uvicorn app:app --reload

Luego abre http://127.0.0.1:8000 y pulsa "Conectar con Spotify".

Las credenciales quedan solo en el servidor. Los tokens se guardan en memoria,
así que al reiniciar el servidor hay que volver a conectar.
"""

import asyncio
import os
import re
import secrets
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

API = "https://api.spotify.com/v1"
AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
SCOPES = "playlist-read-private playlist-read-collaborative"
PLAYLIST_RE = re.compile(r"playlist[/:]([A-Za-z0-9]{22})")
MAX_LINKS = 100
CONCURRENCIA = 4
COOKIE = "sid"
ESTADO_TTL = 600  # segundos que dura válido un intento de login
HERE = Path(__file__).resolve().parent

# Credenciales de tu app en developer.spotify.com. Se leen de variables de entorno
# para no dejar secretos en el código.
CLIENT_ID = os.getenv("SPOTIFY_CLIENT_ID", "PEGA_AQUI_TU_CLIENT_ID")
CLIENT_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET", "PEGA_AQUI_TU_CLIENT_SECRET")
REDIRECT_URI = "http://127.0.0.1:8000/callback"

SESIONES: dict[str, dict[str, Any]] = {}   # sid de cookie -> tokens de Spotify
ESTADOS: dict[str, float] = {}             # state de OAuth -> momento de creación

app = FastAPI(title="Verificador de pautas")


class Consulta(BaseModel):
    links: str = Field(..., description="Links de playlist separados por salto de línea, coma o espacio")
    cancion: str = Field(..., min_length=1, max_length=200)
    parcial: bool = False


class SpotifyError(Exception):
    pass


class TokenVencido(SpotifyError):
    pass


def configurado() -> bool:
    return (
        bool(CLIENT_ID and CLIENT_SECRET)
        and not CLIENT_ID.startswith("PEGA_AQUI")
        and not CLIENT_SECRET.startswith("PEGA_AQUI")
    )


def normalizar(texto: str) -> str:
    """Minúsculas, sin tildes y con espacios simples."""
    texto = unicodedata.normalize("NFD", texto or "")
    texto = "".join(c for c in texto if unicodedata.category(c) != "Mn")
    return re.sub(r"\s+", " ", texto.lower()).strip()


def extraer_ids(texto: str) -> list[str]:
    """IDs de playlist sin duplicados, en el orden en que se pegaron."""
    vistos: set[str] = set()
    ids: list[str] = []
    for pieza in re.split(r"[\s,]+", texto):
        m = PLAYLIST_RE.search(pieza)
        if m and m.group(1) not in vistos:
            vistos.add(m.group(1))
            ids.append(m.group(1))
    return ids


def _limpiar_estados() -> None:
    ahora = time.time()
    for state in [s for s, t in ESTADOS.items() if ahora - t > ESTADO_TTL]:
        ESTADOS.pop(state, None)


async def _pedir_token(datos: dict[str, str]) -> dict[str, Any]:
    """Llama al endpoint de token de Spotify con las credenciales del servidor."""
    async with httpx.AsyncClient() as client:
        try:
            r = await client.post(TOKEN_URL, data=datos, auth=(CLIENT_ID, CLIENT_SECRET), timeout=30)
        except httpx.HTTPError as e:
            raise HTTPException(502, f"Sin conexión con Spotify: {type(e).__name__}") from None
    if r.status_code != 200:
        raise HTTPException(502, f"Spotify rechazó la solicitud de token ({r.status_code}).")
    return r.json()


async def token_valido(sid: str | None) -> str:
    """Devuelve un access token vigente, renovándolo si está por vencer."""
    sesion = SESIONES.get(sid) if sid else None
    if not sesion:
        raise HTTPException(401, "Conecta tu cuenta de Spotify primero.")
    if time.time() > sesion["expira"] - 60:
        try:
            datos = await _pedir_token({
                "grant_type": "refresh_token",
                "refresh_token": sesion["refresh_token"],
            })
        except HTTPException:
            SESIONES.pop(sid, None)
            raise HTTPException(401, "La sesión de Spotify venció. Vuelve a conectar tu cuenta.")
        sesion["access_token"] = datos["access_token"]
        sesion["expira"] = time.time() + datos.get("expires_in", 3600)
        if "refresh_token" in datos:
            sesion["refresh_token"] = datos["refresh_token"]
    return sesion["access_token"]


async def pedir(client: httpx.AsyncClient, token: str, path: str, params: dict | None = None) -> dict:
    try:
        r = await client.get(
            API + path,
            params=params,
            headers={"Authorization": f"Bearer {token}"},
            timeout=30,
        )
    except httpx.HTTPError as e:
        raise SpotifyError(f"Sin conexión con Spotify: {type(e).__name__}") from None

    if r.status_code == 200:
        return r.json()
    if r.status_code == 401:
        raise TokenVencido("Sesión de Spotify vencida (401). Vuelve a conectar tu cuenta.")
    mensajes = {
        403: "Sin permiso para ver esta playlist (403).",
        404: "Playlist no encontrada o no pública (404).",
        429: "Spotify limitó las consultas (429). Espera un momento y vuelve a intentar.",
    }
    raise SpotifyError(mensajes.get(r.status_code, f"Error de Spotify ({r.status_code})."))


async def leer_playlist(client: httpx.AsyncClient, token: str, pid: str, cancion: str, parcial: bool) -> dict[str, Any]:
    meta = await pedir(
        client, token, f"/playlists/{pid}",
        {"fields": "id,name,images,external_urls,owner(display_name)"},
    )
    imagenes = meta.get("images") or []
    url = (meta.get("external_urls") or {}).get("spotify") or f"https://open.spotify.com/playlist/{pid}"

    pistas: list[dict[str, Any]] = []
    offset, total = 0, None
    while total is None or offset < total:
        pagina = await pedir(client, token, f"/playlists/{pid}/tracks", {"limit": 100, "offset": offset})
        total = pagina.get("total", 0)
        items = pagina.get("items") or []
        if not items:
            break
        for i, item in enumerate(items):
            t = (item or {}).get("track")
            if not t:
                # Pistas borradas o no disponibles llegan como null; igual cuentan en la posición.
                continue
            pistas.append({
                "posicion": offset + i + 1,  # 1 = primera canción de la playlist
                "name": t.get("name", ""),
                "artists": ", ".join(a.get("name", "") for a in t.get("artists") or []),
                "url": (t.get("external_urls") or {}).get("spotify", ""),
            })
        offset += 100

    q = normalizar(cancion)
    coincidencias = [
        p for p in pistas
        if normalizar(p["name"]) == q or (parcial and q in normalizar(p["name"]))
    ]
    return {
        "id": pid,
        "name": meta.get("name", ""),
        "owner": (meta.get("owner") or {}).get("display_name", ""),
        "image": imagenes[0].get("url") if imagenes else None,
        "url": url,
        "total_canciones": len(pistas),
        "esta": bool(coincidencias),
        "coincidencias": coincidencias[:5],
        "error": None,
    }


@app.get("/")
async def inicio() -> FileResponse:
    return FileResponse(HERE / "index.html")


@app.get("/api/estado")
async def estado(request: Request) -> dict[str, Any]:
    sesion = SESIONES.get(request.cookies.get(COOKIE) or "")
    return {"configurado": configurado(), "conectado": bool(sesion)}


@app.get("/login")
async def login() -> RedirectResponse:
    if not configurado():
        raise HTTPException(500, "Faltan SPOTIFY_CLIENT_ID o SPOTIFY_CLIENT_SECRET en el servidor.")
    _limpiar_estados()
    state = secrets.token_urlsafe(24)
    ESTADOS[state] = time.time()
    url = AUTH_URL + "?" + urlencode({
        "client_id": CLIENT_ID,
        "response_type": "code",
        "redirect_uri": REDIRECT_URI,
        "scope": SCOPES,
        "state": state,
        "show_dialog": "true",  # permite elegir la cuenta cada vez
    })
    return RedirectResponse(url)


@app.get("/callback")
async def callback(code: str | None = None, state: str | None = None, error: str | None = None) -> RedirectResponse:
    if error:
        raise HTTPException(400, f"Spotify rechazó la autorización: {error}")
    if not state or ESTADOS.pop(state, None) is None:
        raise HTTPException(400, "Intento de conexión inválido o vencido. Vuelve a conectar.")
    if not code:
        raise HTTPException(400, "Falta el código de autorización.")

    datos = await _pedir_token({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": REDIRECT_URI,
    })
    sid = secrets.token_urlsafe(32)
    SESIONES[sid] = {
        "access_token": datos["access_token"],
        "refresh_token": datos.get("refresh_token", ""),
        "expira": time.time() + datos.get("expires_in", 3600),
    }
    resp = RedirectResponse("/")
    resp.set_cookie(COOKIE, sid, httponly=True, samesite="lax", max_age=60 * 60 * 24 * 7)
    return resp


@app.post("/api/desconectar")
async def desconectar(request: Request, response: Response) -> dict[str, bool]:
    SESIONES.pop(request.cookies.get(COOKIE) or "", None)
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.post("/api/verificar")
async def verificar(consulta: Consulta, request: Request) -> dict[str, Any]:
    token = await token_valido(request.cookies.get(COOKIE))

    ids = extraer_ids(consulta.links)
    if not ids:
        raise HTTPException(400, "No encontré links de playlist válidos.")
    if len(ids) > MAX_LINKS:
        raise HTTPException(400, f"Máximo {MAX_LINKS} playlists por consulta.")

    sem = asyncio.Semaphore(CONCURRENCIA)

    async with httpx.AsyncClient() as client:
        async def trabajar(pid: str) -> dict[str, Any]:
            async with sem:
                try:
                    return await leer_playlist(client, token, pid, consulta.cancion, consulta.parcial)
                except SpotifyError as e:
                    return {
                        "id": pid,
                        "name": "",
                        "owner": "",
                        "image": None,
                        "url": f"https://open.spotify.com/playlist/{pid}",
                        "total_canciones": 0,
                        "esta": False,
                        "coincidencias": [],
                        "error": str(e),
                    }

        resultados = await asyncio.gather(*(trabajar(pid) for pid in ids))

    return {
        "cancion": consulta.cancion,
        "total": len(resultados),
        "con_cancion": sum(1 for r in resultados if r["esta"]),
        "playlists": resultados,
    }