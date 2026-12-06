# Google Workspace Plugin

Production Plugin API v1 adapter for the existing Jarvis Google Contacts,
Calendar, and Gmail provider library. It contains no OAuth token or client secret.

The Plugin owns external integration implementation and registration. Jarvis Core
continues to own semantic Capability IDs, planning, validation, runtime permission,
execution, verification, artifacts, and memory.

Install locally:

```powershell
python main.py plugin validate plugins/google_workspace
python main.py plugin install plugins/google_workspace
```
