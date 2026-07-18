"""
MCP Server für Azure Content Understanding (Foundry Tools)

Kapselt die Content Understanding REST API (api-version=2025-11-01) als
MCP-Tools, sodass ein Agent (z. B. ein Foundry Agent über ein Remote-MCP-
Server-Tool) Dokumente/Bilder/Audio/Video über deinen Content Analyzer
auswerten kann.

Auth:
  - Key-basiert:  CU_KEY setzen -> Header "Ocp-Apim-Subscription-Key"
  - Entra ID (empfohlen): CU_KEY NICHT setzen -> DefaultAzureCredential
    (lokal: az login / VS Code Sign-in; in Azure: Managed Identity)

Env-Variablen:
  CU_ENDPOINT           erforderlich, z.B. https://mein-resource.cognitiveservices.azure.com
  CU_KEY                optional, Subscription Key (weglassen -> Entra ID)
  CU_DEFAULT_ANALYZER   optional, Standard-Analyzer-ID falls der Agent keine angibt
  CU_API_VERSION        optional, Default "2025-11-01"
  CU_POLL_INTERVAL_SEC  optional, Default 2
  CU_POLL_TIMEOUT_SEC   optional, Default 120
  MCP_TRANSPORT         optional, "stdio" (Default, lokal) oder "streamable-http" (Remote/Foundry)
  MCP_HOST / MCP_PORT   optional, nur relevant bei streamable-http (Default 0.0.0.0:8000)

Alle Werte koennen alternativ in einer .env-Datei im Arbeitsverzeichnis stehen
(siehe .env.example) -- wird beim Start automatisch per python-dotenv geladen.
Bereits gesetzte echte Umgebungsvariablen (z.B. aus Container-Apps-Secrets)
ueberschreiben dabei die .env-Werte nicht umgekehrt.
"""

import asyncio
import os
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

# Laedt eine .env-Datei aus dem aktuellen Arbeitsverzeichnis (falls vorhanden).
# Bereits gesetzte echte Umgebungsvariablen haben Vorrang (override=False),
# das ist z.B. wichtig, wenn CU_KEY/Secrets ueber Container-Apps-Secrets
# statt per Datei injiziert werden.
load_dotenv()

# ---- Konfiguration ---------------------------------------------------------

CU_ENDPOINT = os.environ.get("CU_ENDPOINT")
if not CU_ENDPOINT:
    raise RuntimeError(
        "CU_ENDPOINT environment variable is required, "
        "e.g. https://<resource>.cognitiveservices.azure.com"
    )
CU_ENDPOINT = CU_ENDPOINT.rstrip("/")

CU_KEY = os.environ.get("CU_KEY")
CU_DEFAULT_ANALYZER = os.environ.get("CU_DEFAULT_ANALYZER")
CU_API_VERSION = os.environ.get("CU_API_VERSION", "2025-11-01")
CU_POLL_INTERVAL_SEC = float(os.environ.get("CU_POLL_INTERVAL_SEC", "2"))
CU_POLL_TIMEOUT_SEC = float(os.environ.get("CU_POLL_TIMEOUT_SEC", "120"))

_credential = None
if not CU_KEY:
    from azure.identity import DefaultAzureCredential

    _credential = DefaultAzureCredential()

_token_cache: dict[str, Any] = {"token": None, "expires_on": 0}


def _get_auth_headers() -> dict[str, str]:
    """Liefert entweder den Key-Header oder ein gültiges Entra-Bearer-Token."""
    if CU_KEY:
        return {"Ocp-Apim-Subscription-Key": CU_KEY}
    now = time.time()
    if not _token_cache["token"] or now > _token_cache["expires_on"] - 60:
        token = _credential.get_token("https://cognitiveservices.azure.com/.default")
        _token_cache["token"] = token.token
        _token_cache["expires_on"] = token.expires_on
    return {"Authorization": f"Bearer {_token_cache['token']}"}


mcp = FastMCP(
    "content-understanding",
    host=os.environ.get("MCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("MCP_PORT", "8000")),
    instructions=(
        "Tools zum Analysieren von Dokumenten, Bildern, Audio und Video mit "
        "einem Azure Content Understanding Analyzer. Nutze analyze_document_url "
        "für öffentlich erreichbare Dateien bzw. SAS-URLs, analyze_document_file "
        "für lokale Dateien. list_analyzers / get_analyzer zeigen, welcher "
        "Analyzer welche Felder extrahiert."
    ),
)


# ---- Hilfsfunktionen --------------------------------------------------------

def _flatten_field(field: dict[str, Any]) -> Any:
    """Wandelt ein CU-Feldobjekt ({"type": ..., "value<Type>": ...}) in einen
    einfachen Python-Wert um (rekursiv für object/array)."""
    field_type = field.get("type")
    if field_type == "object":
        obj = field.get("valueObject", {}) or {}
        return {k: _flatten_field(v) for k, v in obj.items()}
    if field_type == "array":
        items = field.get("valueArray", []) or []
        return [_flatten_field(item) for item in items]
    if field_type:
        value_key = f"value{field_type[0].upper()}{field_type[1:]}"
        if value_key in field:
            return field[value_key]
    return field  # Fallback: unbekannte Form roh zurückgeben


async def _poll_result(client: httpx.AsyncClient, operation_location: str) -> dict[str, Any]:
    deadline = time.monotonic() + CU_POLL_TIMEOUT_SEC
    while True:
        resp = await client.get(operation_location, headers=_get_auth_headers())
        resp.raise_for_status()
        data = resp.json()
        status = data.get("status")
        if status == "Succeeded":
            return data
        if status == "Failed":
            raise RuntimeError(f"Analyze-Operation fehlgeschlagen: {data}")
        if time.monotonic() > deadline:
            raise TimeoutError(
                f"Analyze-Operation nach {CU_POLL_TIMEOUT_SEC}s noch '{status}' "
                f"(Operation: {operation_location})"
            )
        await asyncio.sleep(CU_POLL_INTERVAL_SEC)


def _summarize_result(data: dict[str, Any]) -> dict[str, Any]:
    result = data.get("result", {})
    contents = result.get("contents", [])
    summarized = []
    for c in contents:
        entry: dict[str, Any] = {"path": c.get("path")}
        if "markdown" in c:
            entry["markdown"] = c["markdown"]
        fields = c.get("fields")
        if fields:
            entry["fields"] = {name: _flatten_field(f) for name, f in fields.items()}
        summarized.append(entry)
    return {
        "analyzerId": result.get("analyzerId"),
        "status": data.get("status"),
        "contents": summarized,
        "warnings": result.get("warnings", []),
    }


# ---- Tools ------------------------------------------------------------------

@mcp.tool()
async def list_analyzers() -> list[dict[str, Any]]:
    """Listet alle Analyzer auf, die auf dieser Content-Understanding-Ressource verfügbar sind."""
    url = f"{CU_ENDPOINT}/contentunderstanding/analyzers?api-version={CU_API_VERSION}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=_get_auth_headers())
        resp.raise_for_status()
        data = resp.json()
    return [
        {
            "analyzerId": a.get("analyzerId"),
            "description": a.get("description"),
            "baseAnalyzerId": a.get("baseAnalyzerId"),
            "status": a.get("status"),
        }
        for a in data.get("value", [])
    ]


@mcp.tool()
async def get_analyzer(analyzer_id: str) -> dict[str, Any]:
    """Liefert Details eines Analyzers, inkl. Field Schema (welche Felder er extrahiert)."""
    url = f"{CU_ENDPOINT}/contentunderstanding/analyzers/{analyzer_id}?api-version={CU_API_VERSION}"
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(url, headers=_get_auth_headers())
        resp.raise_for_status()
        return resp.json()


@mcp.tool()
async def analyze_document_url(file_url: str, analyzer_id: Optional[str] = None) -> dict[str, Any]:
    """
    Analysiert eine über URL erreichbare Datei (Dokument/Bild/Audio/Video)
    mit einem Content Understanding Analyzer. Wartet auf den Abschluss der
    (asynchronen) Analyse und liefert Markdown + extrahierte Felder zurück.

    Args:
        file_url: Öffentlich erreichbare URL oder SAS-URL der Datei.
        analyzer_id: Zu verwendender Analyzer. Default: CU_DEFAULT_ANALYZER.
    """
    analyzer = analyzer_id or CU_DEFAULT_ANALYZER
    if not analyzer:
        raise ValueError("Keine analyzer_id übergeben und CU_DEFAULT_ANALYZER ist nicht gesetzt.")

    analyze_url = (
        f"{CU_ENDPOINT}/contentunderstanding/analyzers/{analyzer}:analyze"
        f"?api-version={CU_API_VERSION}"
    )
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(
            analyze_url,
            headers={**_get_auth_headers(), "Content-Type": "application/json"},
            json={"inputs": [{"url": file_url}]},
        )
        resp.raise_for_status()
        operation_location = resp.headers["Operation-Location"]
        result = await _poll_result(client, operation_location)
    return _summarize_result(result)


@mcp.tool()
async def analyze_document_file(file_path: str, analyzer_id: Optional[str] = None) -> dict[str, Any]:
    """
    Analysiert eine lokale Datei (Dokument/Bild/Audio/Video), indem ihre
    Bytes direkt an Content Understanding hochgeladen werden. Nutzen, wenn
    die Datei nicht über eine URL erreichbar ist.

    Args:
        file_path: Pfad zu einer lokalen Datei, die der MCP-Server-Prozess lesen kann.
        analyzer_id: Zu verwendender Analyzer. Default: CU_DEFAULT_ANALYZER.
    """
    analyzer = analyzer_id or CU_DEFAULT_ANALYZER
    if not analyzer:
        raise ValueError("Keine analyzer_id übergeben und CU_DEFAULT_ANALYZER ist nicht gesetzt.")

    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(file_path)
    content = path.read_bytes()

    analyze_url = (
        f"{CU_ENDPOINT}/contentunderstanding/analyzers/{analyzer}:analyzeBinary"
        f"?api-version={CU_API_VERSION}"
    )
    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(
            analyze_url,
            headers={**_get_auth_headers(), "Content-Type": "application/octet-stream"},
            content=content,
        )
        resp.raise_for_status()
        operation_location = resp.headers["Operation-Location"]
        result = await _poll_result(client, operation_location)
    return _summarize_result(result)


if __name__ == "__main__":
    # Lokal/Dev-Default: stdio (z.B. für Claude Desktop, VS Code, `mcp dev`).
    # Für Foundry Agent Service (braucht einen Remote-MCP-Endpoint):
    #     MCP_TRANSPORT=streamable-http python content_understanding_mcp_server.py
    # und hinter HTTPS deployen (Azure Container Apps / App Service / Functions).
    transport = os.environ.get("MCP_TRANSPORT", "stdio")
    mcp.run(transport=transport)
