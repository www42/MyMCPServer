### Prerequisites

```powershell
./.venv/Scripts/activate.ps1
code .env
pip install -r requirements.txt
```

### Start MCP Server
```powershell
python content_understanding_mcp_server.py
```

### Test  MCP Server (in a new terminal)
```powershell
Test-NetConnection -ComputerName 127.0.0.1 -Port 8000
npx @modelcontextprotocol/inspector
```

Browser --> MCP Inspector --> Connect

<img src="./media/MyMCPServer_1.png" width="700">

