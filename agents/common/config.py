"""Environment variable handling and configuration loading."""

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from dotenv import load_dotenv

if TYPE_CHECKING:
    from .models import Customer

load_dotenv()

REGISTRY_URL = os.environ.get("REGISTRY_URL", "http://localhost:8000")
GOOGLE_CLOUD_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT", "")
GOOGLE_CLOUD_LOCATION = os.environ.get("GOOGLE_CLOUD_LOCATION", "global")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash")

USPS_CLIENT_ID = os.environ.get("USPS_CLIENT_ID", "")
USPS_CLIENT_SECRET = os.environ.get("USPS_CLIENT_SECRET", "")
USPS_BASE_URL = os.environ.get("USPS_BASE_URL", "https://apis.usps.com")
ENRICHMENT_CONFIDENCE_THRESHOLD = float(
    os.environ.get("ENRICHMENT_CONFIDENCE_THRESHOLD", "0.7")
)


def get_self_url(port: int) -> str:
    """Return the URL this agent advertises to the registry."""
    return os.environ.get("SELF_URL", f"http://localhost:{port}")


CONFIG_DIR = Path(__file__).resolve().parent.parent.parent / "config"


def load_customers() -> list[dict[str, Any]]:
    """Load pre-seeded customer data from config/customers.yaml."""
    customers_file = CONFIG_DIR / "customers.yaml"
    with open(customers_file, encoding="utf-8") as f:
        data = yaml.safe_load(f)
    customers = data.get("customers", []) if isinstance(data, dict) else []
    return list(customers)


def get_customers() -> list["Customer"]:
    """Return validated Pydantic Customer models."""
    from .models import Customer

    return [Customer(**c) for c in load_customers()]


def get_customer_by_id(customer_id: str) -> "Customer | None":
    """Look up a customer by customer_id."""
    for c in get_customers():
        if c.customer_id == customer_id:
            return c
    return None


def get_customer_by_username(username: str) -> "Customer | None":
    """Look up a customer by username."""
    for c in get_customers():
        if c.username == username:
            return c
    return None
