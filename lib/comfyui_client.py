"""ComfyUI client of the fork's tools: the upstream ComfyUIClient whose server also comes from
production_settings.yaml (comfyui.url). Precedence: COMFYUI_<CAPABILITY>_SERVER_URL > COMFYUI_SERVER_URL > the YAML >
the upstream default. Upstream code (tools/_comfyui/client.py) is not modified."""
from __future__ import annotations

from tools._comfyui.client import ComfyUIClient

from lib import production_settings


class ConfiguredComfyUIClient(ComfyUIClient):
    def __init__(self, capability: str | None = None, server_url: str | None = None):
        super().__init__(server_url=server_url, capability=capability)
        self._explicit = server_url is not None
        if not self._explicit and not self._env_configured():
            self.server_url = str(production_settings.get("comfyui.url")).rstrip("/")

    def _env_configured(self) -> bool:
        return not super().is_default_url

    @property
    def is_default_url(self) -> bool:
        """True only if nothing configured a server: no explicit URL, no env var, no comfyui.url in the YAML."""
        return not (self._explicit or self._env_configured() or production_settings.is_set("comfyui.url"))
