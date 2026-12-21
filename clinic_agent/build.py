"""Put the pieces together from a clinic file and the environment."""

from __future__ import annotations

import os

from .config import Clinic
from .emr.base import Emr
from .emr.fhir import FhirEmr
from .emr.find_control import ControlFinder
from .emr.portal import PortalEmr
from .llm.chat import ChatModel, OpenAICompatible


class SetupError(Exception):
    pass


def build_model() -> ChatModel:
    """MODEL_BASE_URL, MODEL_NAME and MODEL_API_KEY: any OpenAI-compatible endpoint."""
    missing = [n for n in ("MODEL_BASE_URL", "MODEL_NAME", "MODEL_API_KEY") if not os.environ.get(n)]
    if missing:
        raise SetupError(f"set {', '.join(missing)} (see .env.example)")
    return OpenAICompatible(base_url=os.environ["MODEL_BASE_URL"], model=os.environ["MODEL_NAME"], api_key=os.environ["MODEL_API_KEY"],
                            reasoning_effort=os.environ.get("MODEL_REASONING_EFFORT") or None)


def build_emr(clinic: Clinic, model: ChatModel | None = None) -> Emr:
    c = clinic.emr
    if c.kind == "fhir":
        return FhirEmr(c.url, token=c.secret(c.token_env), timeout=c.timeout_seconds)
    username, password = c.secret(c.username_env), c.secret(c.password_env)
    if not username or not password:
        raise SetupError(f"set {c.username_env} and {c.password_env} for {clinic.name}'s portal")
    return PortalEmr(c.url, username=username, password=password, tz=clinic.tz, timeout=c.timeout_seconds,
                     finder=ControlFinder(model) if model else None)
